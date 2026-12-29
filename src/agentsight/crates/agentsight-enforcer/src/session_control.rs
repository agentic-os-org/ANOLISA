//! 单会话 CAS、失效状态和执行端期限；真实内核与测试替身共享同一状态机。

use agentsight_enforcement_protocol::*;
use std::collections::HashMap;
use uuid::Uuid;

mod audit;

/// Resolve a verified v1 memory root lazily, without altering ordinary cgroup registration.
pub type SessionParent<'a> =
    dyn FnMut(u64) -> Result<(CgroupTarget, std::fs::File), RemoteError> + 'a;

/// Resolve the explicit session opt-in before opening a backend or reading a carrier FD.
///
/// # Errors
/// Reject an invalid switch or a request for a guard omitted from this build.
pub fn deployment_enabled() -> Result<bool, RemoteError> {
    let enabled = match std::env::var("AGENTSIGHT_SESSION_ENABLED").as_deref() {
        Err(std::env::VarError::NotPresent) | Ok("" | "0" | "false") => false,
        Ok("1" | "true") => true,
        _ => {
            return Err(failure(
                "invalid_request",
                "AGENTSIGHT_SESSION_ENABLED must be 1, true, 0 or false",
            ));
        }
    };
    if enabled && !cfg!(feature = "cgroup-session-guard") {
        return Err(failure(
            "unsupported_environment",
            "AGENTSIGHT_SESSION_ENABLED requires the cgroup-session-guard build feature",
        ));
    }
    if !enabled
        && (std::env::var_os("AGENTSIGHT_SESSION_CONFIG").is_some()
            || std::env::var_os("AGENTSIGHT_SESSION_BOOTSTRAP_FD").is_some())
    {
        log::warn!(
            "session protection disabled; ignoring session settings without AGENTSIGHT_SESSION_ENABLED=1"
        );
    }
    Ok(enabled)
}

/// 内核后端必须先使旧授权失效，且在新规则完全提交后才能确认成功。
pub trait SessionKernel: Send {
    /// Advance pending FD handoffs only while the parent registration is live.
    fn poll_carrier(&mut self, _live: &dyn Fn(Uuid) -> bool, _parent: &mut SessionParent<'_>) {}

    /// Take the single new registration created during the last carrier poll.
    fn take_registration(&mut self) -> Option<SessionInstanceStatus> {
        None
    }

    /// 从已登记容器提供正确文件视图，不接受普通请求指定宿主路径。
    fn provide_target(
        &mut self,
        _target: CgroupTarget,
        _view: std::fs::File,
    ) -> Result<(), RemoteError> {
        Err(failure(
            "unsupported_environment",
            "trusted session target provider unavailable",
        ))
    }
    /// 每次最多取一批真实拒绝事件，不以空实现宣称完整审计。
    fn take_audit(&mut self) -> Result<Vec<SessionAuditEvent>, RemoteError> {
        Ok(Vec::new())
    }
    /// 内核身份、继承和审计错误计数。
    fn audit_error_count(&self) -> Result<u64, RemoteError> {
        Ok(0)
    }
    /// 当前候选执行能力，不代表 AW 已接入。
    fn capabilities(&self) -> SessionCapabilities;
    /// 由可信对象库解析实例，不能从普通请求取得裸 PID。
    fn register(
        &mut self,
        registration_id: Uuid,
        key: Uuid,
    ) -> Result<SessionInstanceStatus, RemoteError>;
    /// 核验实际实例、载体交付和内核状态。
    fn instance_ready(&self, registration_id: Uuid) -> bool;
    /// 只有内核明确标记退出才返回真，不把未知状态当成销毁。
    fn instance_destroyed(&self, registration_id: Uuid) -> bool;
    /// 保留失效记录，使该身份不能退回宽松基线。
    fn invalidate(&mut self, request: &SessionPolicyRequest) -> Result<(), RemoteError>;
    /// 不能记录阻断状态时，停止该 Runtime 的无记录缺省放行。
    fn disable_default_access(&self, registration_id: Uuid) -> Result<(), RemoteError>;
    /// 准备对象/规则并提交固定期限；失败后该会话必须保持失效。
    fn install(
        &mut self,
        request: &SessionPolicyRequest,
        deadline_ns: Option<u64>,
    ) -> Result<(), RemoteError>;
    /// 当前单调时间，必须与 BPF ktime 采用同一时钟。
    fn monotonic_ns(&self) -> Result<u64, RemoteError>;
    /// 有界核验时钟关系，绝对期限不能因重试延长。
    fn deadline_ns(&self, valid_until_ms: u64) -> Result<u64, RemoteError>;
}

struct Record {
    status: SessionPolicyStatus,
    deadline: Option<u64>,
    bytes: usize,
}

/// 有界授权记录，worker 仅代理请求，记录由 Sight 持有者保存。
pub struct SessionController<K> {
    kernel: K,
    instances: HashMap<Uuid, SessionInstanceStatus>,
    records: HashMap<Uuid, Record>,
    metadata_bytes: usize,
    audit: audit::AuditState,
}
impl<K: SessionKernel> SessionController<K> {
    /// 不创建授权，不以接口存在代替真实核验。
    pub fn new(kernel: K) -> Self {
        Self {
            kernel,
            instances: HashMap::new(),
            records: HashMap::new(),
            metadata_bytes: 0,
            audit: audit::AuditState::default(),
        }
    }
    /// 可信启动器的内部交付入口；普通 UDS 请求不能取得该可变后端。
    pub fn kernel_mut(&mut self) -> &mut K {
        &mut self.kernel
    }
    /// 后端的只读观测入口。
    pub fn kernel(&self) -> &K {
        &self.kernel
    }
    /// 容器仍有活跃/失败待处置会话时，不允许撤销其保护范围。
    pub fn depends_on(&self, registration_id: Uuid) -> bool {
        !self.kernel.instance_destroyed(registration_id)
            && self.records.values().any(|record| {
                record.status.request.registration_id == registration_id
                    && !matches!(
                        record.status.state,
                        SessionPolicyState::Revoked | SessionPolicyState::Expired
                    )
            })
    }
    /// 执行候选操作；无副作用错误与提交未知错误分别返回。
    pub fn dispatch(
        &mut self,
        operation: SessionOperation,
    ) -> Result<SessionResponse, RemoteError> {
        operation
            .validate()
            .map_err(|error| failure("invalid_request", error.to_string()))?;
        self.refresh_audit();
        match operation {
            SessionOperation::GetAudit {
                after_sequence,
                limit,
            } => self
                .audit
                .page(after_sequence, limit)
                .map(SessionResponse::Audit),
            SessionOperation::GetCapabilities => {
                Ok(SessionResponse::Capabilities(self.kernel.capabilities()))
            }
            SessionOperation::RegisterInstance {
                registration_id,
                instance_key,
            } => {
                let existing = self
                    .instances
                    .values()
                    .find(|value| value.instance_key == instance_key)
                    .cloned();
                if let Some(mut value) = existing {
                    if value.registration_id != registration_id {
                        return Err(failure(
                            "registration_conflict",
                            "instance belongs to another root",
                        ));
                    }
                    value.coverage_ready = self.kernel.instance_ready(registration_id);
                    return Ok(SessionResponse::Instance(value));
                }
                if self.instances.contains_key(&registration_id) {
                    return Err(failure(
                        "registration_conflict",
                        "container registration already belongs to a Runtime lifetime",
                    ));
                }
                if self.instances.len() >= MAX_SESSION_INSTANCES {
                    return Err(failure(
                        "capacity_exceeded",
                        "retained session instance limit",
                    ));
                }
                let value = self.kernel.register(registration_id, instance_key)?;
                self.instances.insert(registration_id, value.clone());
                Ok(SessionResponse::Instance(value))
            }
            SessionOperation::Apply(request) => self.apply(request).map(SessionResponse::Policy),
            SessionOperation::Get { authorization_id } => {
                self.status(authorization_id).map(SessionResponse::Policy)
            }
            SessionOperation::List { registration_id } => {
                self.require_instance(registration_id)?;
                let ids: Vec<_> = self
                    .records
                    .iter()
                    .filter(|(_, value)| value.status.request.registration_id == registration_id)
                    .map(|(id, _)| *id)
                    .collect();
                let mut statuses = Vec::with_capacity(ids.len());
                for id in ids {
                    statuses.push(self.status(id)?);
                }
                Ok(SessionResponse::Policies(statuses))
            }
            SessionOperation::Revoke {
                authorization_id,
                expected_version,
            } => {
                let record = self
                    .records
                    .get(&authorization_id)
                    .ok_or_else(|| failure("not_found", "unknown authorization"))?;
                if record.status.request.security_version != expected_version {
                    return Err(failure("generation_conflict", "stale session revoke"));
                }
                let request = record.status.request.clone();
                self.invalidate(&request)?;
                let record = self
                    .records
                    .get_mut(&authorization_id)
                    .ok_or_else(|| failure("not_found", "authorization disappeared"))?;
                record.status.state = SessionPolicyState::Revoked;
                record.status.policy_committed = false;
                record.status.coverage_ready = false;
                self.status(authorization_id).map(SessionResponse::Policy)
            }
        }
    }
    fn require_instance(&self, registration_id: Uuid) -> Result<(), RemoteError> {
        self.instances
            .get(&registration_id)
            .map(|_| ())
            .ok_or_else(|| failure("not_found", "container registration has no Runtime"))
    }

    fn apply(&mut self, request: SessionPolicyRequest) -> Result<SessionPolicyStatus, RemoteError> {
        let registration_id = request.registration_id;
        self.require_instance(registration_id)?;
        if self.kernel.instance_destroyed(registration_id) {
            return Err(failure("target_stale", "session instance was destroyed"));
        }
        if let Some(record) = self.records.get(&request.authorization_id) {
            let old = &record.status.request;
            if record.status.state == SessionPolicyState::Revoked {
                return Err(failure(
                    "binding_conflict",
                    "revoked session is terminal; use a new session key and authorization ID",
                ));
            }
            if old.registration_id != registration_id || old.session_key != request.session_key {
                return Err(failure(
                    "binding_conflict",
                    "authorization identity cannot change",
                ));
            }
            if old == &request {
                return self.status(request.authorization_id);
            }
            if request.expected_version != old.security_version
                || request.security_version <= old.security_version
            {
                return Err(failure(
                    "generation_conflict",
                    "stale or conflicting session version",
                ));
            }
        } else {
            if request.expected_version != 0 {
                return Err(failure(
                    "generation_conflict",
                    "first session version requires zero expected version",
                ));
            }
            if self.records.values().any(|value| {
                value.status.request.registration_id == registration_id
                    && value.status.request.session_key == request.session_key
            }) {
                return Err(failure(
                    "binding_conflict",
                    "identity already has a stable authorization",
                ));
            }
            let count = self
                .records
                .values()
                .filter(|value| value.status.request.registration_id == registration_id)
                .count();
            if self.records.len() >= MAX_SESSION_RECORDS || count >= MAX_INSTANCE_SESSIONS {
                self.disable_default_access(registration_id)?;
                return Err(failure(
                    "capacity_exceeded",
                    "retained session record limit",
                ));
            }
        }
        // 身份摘要相同但原文不同不能共用内核索引。
        let digest = request
            .session_key
            .digest()
            .map_err(|error| failure("invalid_request", error.to_string()))?;
        for value in self.records.values() {
            if value.status.request.registration_id == registration_id
                && value.status.request.session_key != request.session_key
                && value
                    .status
                    .request
                    .session_key
                    .digest()
                    .map_err(|error| failure("internal_error", error.to_string()))?
                    == digest
            {
                return Err(failure("binding_conflict", "session encoding collision"));
            }
        }
        if !self.kernel.instance_ready(registration_id) {
            return Err(failure(
                "unsupported_environment",
                "instance or delegated carrier not verified",
            ));
        }
        let deadline = request
            .valid_until_ms
            .map(|until| self.kernel.deadline_ns(until))
            .transpose()?;
        let bytes = serde_json::to_vec(&request)
            .map_err(|error| failure("invalid_request", error.to_string()))?
            .len();
        let old_bytes = self
            .records
            .get(&request.authorization_id)
            .map_or(0, |value| value.bytes);
        let next = self
            .metadata_bytes
            .saturating_sub(old_bytes)
            .saturating_add(bytes);
        if next > MAX_SESSION_METADATA {
            // 新版本未准入时仍失效旧授权；保留旧请求供客户端对账。
            if let Some(old) = self
                .records
                .get(&request.authorization_id)
                .map(|value| value.status.request.clone())
            {
                self.invalidate(&old)?;
                self.mark_blocked(request.authorization_id);
            } else {
                self.disable_default_access(registration_id)?;
            }
            return Err(failure("capacity_exceeded", "session metadata limit"));
        }
        self.invalidate(&request)?;
        self.mark_blocked(request.authorization_id);
        let id = request.authorization_id;
        let status = SessionPolicyStatus {
            request: request.clone(),
            deadline_ns: deadline.map(|value| value.to_string()),
            state: SessionPolicyState::Blocked,
            policy_committed: false,
            coverage_ready: false,
            gaps: gaps(),
        };
        self.records.insert(
            id,
            Record {
                status,
                deadline,
                bytes,
            },
        );
        self.metadata_bytes = next;
        // 先记录高水位和失效状态；准备/安装失败不会恢复旧宽权限。
        self.kernel.install(&request, deadline)?;
        let record = self
            .records
            .get_mut(&id)
            .ok_or_else(|| failure("not_found", "authorization disappeared"))?;
        record.status.state = SessionPolicyState::Enforced;
        record.status.policy_committed = true;
        self.status(id)
    }
    fn mark_blocked(&mut self, id: Uuid) {
        if let Some(old) = self.records.get_mut(&id) {
            old.status.state = SessionPolicyState::Blocked;
            old.status.policy_committed = false;
            old.status.coverage_ready = false;
        }
    }
    fn disable_default_access(&self, registration_id: Uuid) -> Result<(), RemoteError> {
        self.kernel
            .disable_default_access(registration_id)
            .map_err(|error| {
                failure(
                    "commit_indeterminate",
                    format!("could not disable missing-policy access: {}", error.message),
                )
            })
    }
    fn invalidate(&mut self, request: &SessionPolicyRequest) -> Result<(), RemoteError> {
        self.kernel.invalidate(request).map_err(|error| {
            let fallback = self.disable_default_access(request.registration_id);
            if let Some(old) = self.records.get_mut(&request.authorization_id) {
                old.status.state = SessionPolicyState::Degraded;
                old.status.coverage_ready = false;
                if !old
                    .status
                    .gaps
                    .iter()
                    .any(|gap| gap == "session_revocation_indeterminate")
                {
                    old.status
                        .gaps
                        .push("session_revocation_indeterminate".into());
                }
            }
            let message = match fallback {
                Ok(()) => error.message,
                Err(fallback) => format!("{}; {}", error.message, fallback.message),
            };
            failure("commit_indeterminate", message)
        })
    }
    fn status(&mut self, id: Uuid) -> Result<SessionPolicyStatus, RemoteError> {
        let now = self.kernel.monotonic_ns()?;
        let record = self
            .records
            .get_mut(&id)
            .ok_or_else(|| failure("not_found", "unknown authorization"))?;
        let registration_id = record.status.request.registration_id;
        if self.kernel.instance_destroyed(registration_id) {
            record.status.state = SessionPolicyState::Revoked;
            record.status.policy_committed = false;
            if !record
                .status
                .gaps
                .iter()
                .any(|gap| gap == "session_instance_destroyed")
            {
                record.status.gaps.push("session_instance_destroyed".into());
            }
        } else if !matches!(
            record.status.state,
            SessionPolicyState::Revoked | SessionPolicyState::Blocked
        ) && record.deadline.is_some_and(|deadline| now >= deadline)
        {
            record.status.state = SessionPolicyState::Expired;
            record.status.policy_committed = false;
        }
        record.status.coverage_ready = record.status.state == SessionPolicyState::Enforced
            && self.kernel.instance_ready(registration_id);
        let mut status = record.status.clone();
        if status.state == SessionPolicyState::Enforced && !status.coverage_ready {
            status.state = SessionPolicyState::Degraded;
            status.gaps.push("session_instance_unverified".into());
        }
        Ok(status)
    }
}
/// 持有者内的会话执行代理，不把 FD 交付接口暴露给普通 UDS 客户端。
pub trait SessionExecution: Send {
    /// Give the holder a bounded opportunity to service the private carrier socket.
    fn poll_carrier(&mut self, _live: &dyn Fn(Uuid) -> bool, _parent: &mut SessionParent<'_>) {}

    /// worker 失联期间仍有界接收真实拒绝。
    fn tick(&mut self) {}
    /// 核验过的父容器视图。
    fn provide_target(
        &mut self,
        target: CgroupTarget,
        view: std::fs::File,
    ) -> Result<(), RemoteError>;
    /// 会话操作。
    fn execute(&mut self, operation: SessionOperation) -> Result<SessionResponse, RemoteError>;
    /// 活动会话仍依赖父范围。
    fn depends_on(&self, registration_id: Uuid) -> bool;
}
impl<K: SessionKernel> SessionExecution for SessionController<K> {
    fn poll_carrier(&mut self, live: &dyn Fn(Uuid) -> bool, parent: &mut SessionParent<'_>) {
        self.kernel.poll_carrier(live, parent);
        if let Some(status) = self.kernel.take_registration() {
            self.instances
                .entry(status.registration_id)
                .or_insert(status);
        }
    }

    fn tick(&mut self) {
        self.refresh_audit();
    }
    fn provide_target(
        &mut self,
        target: CgroupTarget,
        view: std::fs::File,
    ) -> Result<(), RemoteError> {
        self.kernel.provide_target(target, view)
    }
    fn execute(&mut self, operation: SessionOperation) -> Result<SessionResponse, RemoteError> {
        self.dispatch(operation)
    }
    fn depends_on(&self, registration_id: Uuid) -> bool {
        SessionController::depends_on(self, registration_id)
    }
}
fn gaps() -> Vec<String> {
    [
        "candidate_abi_not_product_integration",
        "existing_memory_mappings_outside_scope",
        "asynchronous_io_outside_scope",
        "whole_sidecar_recovery_unavailable",
    ]
    .into_iter()
    .map(str::to_owned)
    .collect()
}
/// 可据错误码分流，不把诊断文字当机器协议。
pub(crate) fn failure(code: &str, message: impl Into<String>) -> RemoteError {
    RemoteError {
        code: code.into(),
        message: message.into(),
    }
}
