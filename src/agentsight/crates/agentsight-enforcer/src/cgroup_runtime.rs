//! cgroup 控制执行核心，真实内核执行与受信对象来源分离；不复用旧 PID 身份。

use std::collections::HashMap;

use agentsight_enforcement_protocol::{
    CgroupAdditionalAttributes, CgroupBindingState, CgroupBindingStatus, CgroupCapabilities,
    CgroupCoverageMode, CgroupFileCapabilities, CgroupHierarchy, CgroupOperation,
    CgroupPolicyRequest, CgroupRequest, CgroupResponse, CgroupTarget, KubernetesCgroupIdentity,
    ObservedCgroupRegistrationRequest, ObservedCgroupResponse, ObservedCgroupTarget, RemoteError,
};
use uuid::Uuid;

mod audit;
use audit::AuditState;
mod backend;
mod config;
pub mod holder;
mod relay;
pub use relay::CgroupRelay;
mod provider;
pub use backend::{CgroupBackend, CgroupExecution};
pub use config::CgroupDeployment;
#[cfg(test)]
mod tests;
pub use provider::CgroupObjectProvider;

use crate::cgroup_file_guard::{CgroupFileGuard, GuardError, RegisteredCgroup, RegisteredFileView};

/// 提供者是服务端配置的信任边界，不从控制请求内接收任意宿主路径。
///
/// 实现必须持有对象并核对容器归属/代际；未知时失败，不把客户端声明当证明。
pub trait CgroupProvider: Send {
    /// 从可信提供者取得实际目录、核验层级并生成登记身份；不要求普通请求自报归属。
    fn register(
        &mut self,
        request: &agentsight_enforcement_protocol::CgroupRegistrationRequest,
    ) -> Result<RegisteredCgroup, RemoteError>;
    /// 是否选择了无挂载部署，而不是目录登记。
    fn observed_mode(&self) -> bool {
        false
    }
    /// 仅在可信内核证据可用时构造无挂载目标。
    fn register_observed(
        &self,
        _request: &ObservedCgroupRegistrationRequest,
        _registration_id: Uuid,
    ) -> Result<RegisteredCgroup, RemoteError> {
        Err(crate::backend::observed_target_unavailable())
    }
    /// 该登记的正确业务文件根视图。
    fn view(&mut self, target: &CgroupTarget) -> Result<RegisteredFileView, RemoteError>;
    /// 按声明的模式核验准入；full读写须证明完整映射范围，不能用局部PID扫描替代。
    fn preflight(
        &mut self,
        target: &CgroupTarget,
        policy: &CgroupPolicyRequest,
    ) -> Result<(), RemoteError>;
    /// 当前提供者是否具备经验证的完整恢复保证；默认不广告持续恢复。
    fn persistent_lifetime(&self) -> bool {
        false
    }
    /// 当前对象是否仍与提供者登记的文件视图一致。
    fn check_lifetime(&mut self) -> bool {
        self.persistent_lifetime()
    }
}

struct Record {
    status: CgroupBindingStatus,
    last_request: CgroupPolicyRequest,
    transaction_id: Uuid,
}

/// 带生命周期记录和幂等处理的实际控制核心；由同内核受信常驻持有者管理。
pub struct CgroupRuntime<P> {
    guard: CgroupFileGuard,
    provider: P,
    targets: HashMap<Uuid, CgroupTarget>,
    records: HashMap<Uuid, Record>,
    generations: HashMap<Uuid, u32>,
    released: Vec<Uuid>,
    metadata_bytes: usize,
    worker_restart_recovery: bool,
    audit: AuditState,
    sessions: Option<Box<dyn crate::session_control::SessionExecution>>,
}

impl<P: CgroupProvider> CgroupRuntime<P> {
    /// 所有必要 hooks 加载成功后才创建执行核心，失败不返回假ready。
    pub fn load(provider: P) -> Result<Self, GuardError> {
        let guard = if provider.observed_mode() {
            CgroupFileGuard::load_observed()?
        } else {
            CgroupFileGuard::load()?
        };
        Ok(Self {
            guard,
            provider,
            targets: HashMap::new(),
            records: HashMap::new(),
            generations: HashMap::new(),
            released: Vec::new(),
            metadata_bytes: 0,
            worker_restart_recovery: false,
            audit: AuditState::default(),
            sessions: None,
        })
    }

    /// 由部署侧准备私有bpffs，先保活内核再接受请求；真实引用由Sight持有，不转交SecCore。
    pub fn load_pinned(provider: P, directory: &std::path::Path) -> Result<Self, GuardError> {
        let mut runtime = Self::load(provider)?;
        runtime.guard.pin_kernel(directory)?;
        Ok(runtime)
    }

    /// 仅由可信 holder 接入会话执行器，不改变旧容器或 PID 后端。
    pub fn attach_sessions(
        &mut self,
        sessions: Box<dyn crate::session_control::SessionExecution>,
    ) -> Result<(), RemoteError> {
        if self.sessions.is_some() {
            return Err(failure(
                "registration_conflict",
                "session execution already attached",
            ));
        }
        self.sessions = Some(sessions);
        Ok(())
    }

    fn dispatch_session(
        &mut self,
        operation: agentsight_enforcement_protocol::SessionOperation,
    ) -> Result<CgroupResponse, RemoteError> {
        use agentsight_enforcement_protocol::{
            SESSION_CARRIER_ABI, SessionCapabilities, SessionOperation, SessionResponse,
        };
        let Some(sessions) = &mut self.sessions else {
            return if matches!(operation, SessionOperation::GetCapabilities) {
                Ok(CgroupResponse::Session(SessionResponse::Capabilities(
                    SessionCapabilities {
                        carrier_abi: SESSION_CARRIER_ABI,
                        gaps: vec!["session_execution_disabled".into()],
                        ..Default::default()
                    },
                )))
            } else {
                Err(failure(
                    "unsupported_environment",
                    "session execution disabled",
                ))
            };
        };
        match &operation {
            SessionOperation::RegisterInstance {
                registration_id, ..
            } => {
                let target = self
                    .targets
                    .get(registration_id)
                    .ok_or_else(|| failure("not_found", "unknown session parent root"))?
                    .clone();
                self.guard
                    .verify_registration(*registration_id)
                    .map_err(guard_error)?;
                let view = self
                    .provider
                    .view(&target)?
                    .session_root()
                    .map_err(guard_error)?;
                sessions.provide_target(target, view)?;
            }
            SessionOperation::Apply(request) => {
                let id = request.registration_id;
                if !self.targets.contains_key(&id) {
                    return Err(failure(
                        "target_stale",
                        "session parent registration was released",
                    ));
                }
                self.guard.verify_registration(id).map_err(guard_error)?;
            }
            _ => {}
        }
        sessions.execute(operation).map(CgroupResponse::Session)
    }

    /// 处理既定子协议；未知/失败不回退 PID，不隐式撤销原策略。
    pub fn dispatch(&mut self, request: CgroupRequest) -> Result<CgroupResponse, RemoteError> {
        request.validate().map_err(|error| {
            failure(
                match error {
                    agentsight_enforcement_protocol::CgroupControlError::UnsupportedVersion(_) => {
                        "unsupported_protocol"
                    }
                    _ => "invalid_request",
                },
                error.to_string(),
            )
        })?;
        self.refresh_audit();
        let result = match request.operation {
            CgroupOperation::Session(operation) => self.dispatch_session(operation),
            CgroupOperation::GetCapabilities => {
                Ok(CgroupResponse::Capabilities(CgroupCapabilities {
                    cgroup: CgroupFileCapabilities {
                        read: self.worker_restart_recovery,
                        write: self.worker_restart_recovery,
                        delete: self.worker_restart_recovery,
                        coverage_modes: if self.worker_restart_recovery {
                            vec![CgroupCoverageMode::FileSyscalls]
                        } else {
                            Vec::new()
                        },
                    },
                    hierarchies: if self.provider.observed_mode() {
                        vec![CgroupHierarchy::V1Memory]
                    } else {
                        vec![CgroupHierarchy::V1Memory, CgroupHierarchy::V2Unified]
                    },
                    target_registration: true,
                    file_resolution: true,
                    kernel_enforcement: true,
                    exact_file_delete_protection: self.worker_restart_recovery,
                    directory_tree_delete_protection: self.worker_restart_recovery,
                    include_descendants: true,
                    directory_tree: false,
                    pinned_restart_recovery: false,
                    enforcer_restart_recovery: self.worker_restart_recovery,
                    audit_ready: self.audit.ready(),
                    gaps: vec![
                        "directory_tree_partially_supported".into(),
                        "restart_recovery_unavailable".into(),
                        "mapping_preflight_unavailable".into(),
                        "nonfreezing_admission_unavailable".into(),
                        self.audit.gap().into(),
                    ],
                }))
            }
            CgroupOperation::RegisterObservedCgroupTarget(request) => {
                self.register_observed(request)
            }
            CgroupOperation::RegisterCgroupTarget(request) => {
                if self.provider.observed_mode() {
                    return Err(failure(
                        "unsupported_environment",
                        "holder uses observed registration",
                    ));
                }
                // 即使是幂等重试也先复核真实对象存活，不能按数字ID返回旧登记。
                let registered = self.provider.register(&request)?;
                let target = registered.target().clone();
                if target.kernel_boot_id != request.kernel_boot_id
                    || target.hierarchy != request.hierarchy
                    || target.cgroup_id != request.cgroup_id
                    || request
                        .root_level
                        .is_some_and(|level| level != target.root_level)
                {
                    return Err(failure(
                        "target_stale",
                        "provider target differs from registration request",
                    ));
                }
                if self.released.contains(&target.registration_id) {
                    return Err(failure("target_stale", "registration was released"));
                }
                if let Some(previous) = self.targets.get(&target.registration_id) {
                    return if previous == &target {
                        Ok(CgroupResponse::Registered(previous.clone()))
                    } else {
                        Err(failure(
                            "registration_conflict",
                            "registration belongs to a different object or view",
                        ))
                    };
                }
                self.guard.register(registered).map_err(guard_error)?;
                self.generations.insert(target.registration_id, 0);
                self.targets.insert(target.registration_id, target.clone());
                Ok(CgroupResponse::Registered(target))
            }
            CgroupOperation::ApplyCgroupFilePolicy(policy) => {
                self.apply(policy).map(CgroupResponse::Binding)
            }
            CgroupOperation::GetBinding { binding_id } => {
                self.status(binding_id).map(CgroupResponse::Binding)
            }
            CgroupOperation::ListBindings => {
                let ids: Vec<_> = self.records.keys().copied().collect();
                let mut statuses = Vec::new();
                for id in ids {
                    statuses.push(self.status(id)?);
                }
                Ok(CgroupResponse::Bindings(statuses))
            }
            CgroupOperation::GetCgroupAudit {
                after_sequence,
                limit,
            } => self
                .audit_page(after_sequence, limit)
                .map(CgroupResponse::Audit),
            CgroupOperation::DetachCgroupFilePolicy(request) => {
                if self
                    .sessions
                    .as_ref()
                    .is_some_and(|sessions| sessions.depends_on(request.registration_id))
                {
                    return Err(failure(
                        "binding_conflict",
                        "active sessions depend on this container baseline",
                    ));
                }
                let record = self
                    .records
                    .get(&request.binding_id)
                    .ok_or_else(|| failure("not_found", "binding not found"))?;
                let requires_kernel = check_detach(&record.status, &request)?;
                if record.status.state != CgroupBindingState::Detached {
                    if requires_kernel {
                        self.guard
                            .detach(request.registration_id, request.expected_generation)
                            .map_err(guard_error)?;
                    }
                    let record = self
                        .records
                        .get_mut(&request.binding_id)
                        .ok_or_else(|| failure("not_found", "binding not found"))?;
                    record.status.state = CgroupBindingState::Detached;
                    record.status.policy_committed = false;
                    record.status.coverage_ready = false;
                }
                self.status(request.binding_id)
                    .map(CgroupResponse::Detached)
            }
            CgroupOperation::ReleaseCgroupTarget { registration_id } => {
                if self
                    .sessions
                    .as_ref()
                    .is_some_and(|sessions| sessions.depends_on(registration_id))
                {
                    return Err(failure(
                        "binding_conflict",
                        "active sessions depend on this container root",
                    ));
                }
                if self.released.contains(&registration_id) {
                    return Ok(CgroupResponse::Released { registration_id });
                }
                if !self.targets.contains_key(&registration_id) {
                    return Err(failure("not_found", "registration not found"));
                }
                if self.records.values().any(|record| {
                    record.status.target.registration_id == registration_id
                        && record.status.policy_committed
                }) {
                    return Err(failure("binding_conflict", "active binding exists"));
                }
                // 逻辑释放并保留引用，直到持有者确认内核检查结束；不提前重用scope/域。
                self.released.push(registration_id);
                self.targets.remove(&registration_id);
                Ok(CgroupResponse::Released { registration_id })
            }
        };
        if self.provider.observed_mode() {
            result.map(observed_response)
        } else {
            result
        }
    }

    fn register_observed(
        &mut self,
        request: ObservedCgroupRegistrationRequest,
    ) -> Result<CgroupResponse, RemoteError> {
        if !self.provider.observed_mode() {
            return Err(crate::backend::observed_target_unavailable());
        }
        // 只复用同一个内核根的登记。实例换代时，旧绑定的清理不能阻塞新根。
        let id = self
            .targets
            .values()
            .find(|target| {
                target.kernel_boot_id == request.kernel_boot_id
                    && target.hierarchy == request.hierarchy
                    && target.cgroup_id == request.cgroup_id
            })
            .map_or_else(Uuid::new_v4, |target| target.registration_id);
        let registration = self.provider.register_observed(&request, id)?;
        let target = registration.target().clone();
        if let Some(previous) = self.targets.get(&id) {
            if previous != &target {
                return Err(failure(
                    "registration_conflict",
                    "registered root belongs to a different instance or view",
                ));
            }
            self.guard.verify_registration(id).map_err(guard_error)?;
        } else {
            self.guard.register(registration).map_err(guard_error)?;
            self.generations.insert(id, 0);
            self.targets.insert(id, target.clone());
        }
        Ok(CgroupResponse::Registered(target))
    }

    fn apply(&mut self, policy: CgroupPolicyRequest) -> Result<CgroupBindingStatus, RemoteError> {
        let target = self
            .targets
            .get(&policy.registration_id)
            .ok_or_else(|| failure("not_found", "registration not found"))?
            .clone();
        let previous_id = match check_update(
            &self.records,
            self.generations.get(&policy.registration_id).copied(),
            &policy,
        )? {
            Update::Retry => return self.status(policy.binding_id),
            Update::Install(previous) => previous,
        };
        if !self.worker_restart_recovery
            && (!self.guard.kernel_pinned() || !self.provider.persistent_lifetime())
        {
            return Err(failure(
                "unsupported_environment",
                "persistent object/kernel lifetime unavailable",
            ));
        }
        let policy_bytes = serde_json::to_vec(&policy)
            .map_err(|error| failure("invalid_request", error.to_string()))?
            .len();
        // Retry已提前返回；新版本使用新ID，不会覆盖现有Record或再次序列化旧策略。
        let next_bytes = self.metadata_bytes.saturating_add(policy_bytes);
        if next_bytes > 512 * 1024 || self.records.len() >= 256 {
            return Err(failure(
                "capacity_exceeded",
                "binding metadata budget exhausted; no policy changed",
            ));
        }
        self.provider.preflight(&target, &policy)?;
        let view = self.provider.view(&target)?;
        let resolved = view.resolve(&policy).map_err(guard_error)?;
        // 真实文件引用由Sight执行组件持有，不要求SecCore长期托管。
        if policy
            .file_view_generation
            .is_some_and(|expected| expected != target.file_view_generation)
        {
            return Err(failure(
                "file_view_unavailable",
                "file view generation mismatch",
            ));
        }
        let commit = self
            .guard
            .apply_resolved(policy.registration_id, policy.expected_generation, resolved)
            .map_err(guard_error)?;
        let status = CgroupBindingStatus {
            target,
            binding_id: policy.binding_id,
            policy_id: policy.policy_id.clone(),
            policy_revision: policy.policy_revision.clone(),
            coverage_mode: policy.coverage_mode,
            superseded_by_binding_id: None,
            generation: commit.generation,
            state: CgroupBindingState::Enforced,
            policy_committed: true,
            coverage_ready: true,
            audit_ready: false,
            gaps: match policy.coverage_mode {
                CgroupCoverageMode::Full => Vec::new(),
                CgroupCoverageMode::FileSyscalls => vec![
                    "existing_memory_mappings_outside_scope".into(),
                    "asynchronous_io_outside_scope".into(),
                    "preauthorized_inflight_operations_outside_scope".into(),
                ],
            },
        };
        self.generations
            .insert(policy.registration_id, commit.generation);
        self.metadata_bytes = next_bytes;
        let binding_id = status.binding_id;
        self.records.insert(
            binding_id,
            Record {
                status,
                last_request: policy,
                transaction_id: commit.transaction_id,
            },
        );
        // 只有内核切换成功后才将旧版本记为终态；准备或安装失败不会改旧状态。
        if let Some(previous) = previous_id.and_then(|id| self.records.get_mut(&id)) {
            previous.status.state = CgroupBindingState::Superseded;
            previous.status.policy_committed = false;
            previous.status.coverage_ready = false;
            previous.status.superseded_by_binding_id = Some(binding_id);
        }
        let status = self.status(binding_id).map_err(|error| {
            failure(
                "commit_indeterminate",
                format!(
                    "kernel generation {} committed but status verification failed: {}",
                    commit.generation, error.message
                ),
            )
        })?;
        if self.provider.observed_mode() && !status.coverage_ready {
            return Err(failure(
                "commit_indeterminate",
                "observed target could not be verified after activation; query binding",
            ));
        }
        Ok(status)
    }

    fn status(&mut self, id: Uuid) -> Result<CgroupBindingStatus, RemoteError> {
        let errors = self.guard.identity_errors().map_err(guard_error)?;
        let record = self
            .records
            .get_mut(&id)
            .ok_or_else(|| failure("not_found", "binding not found"))?;
        if record.status.policy_committed
            && (errors > 0
                || self
                    .guard
                    .verify_active(
                        record.status.target.registration_id,
                        record.status.generation,
                    )
                    .is_err()
                || (!self.worker_restart_recovery
                    && (!self.guard.kernel_pinned() || !self.provider.check_lifetime())))
        {
            record.status.state = CgroupBindingState::Degraded;
            record.status.coverage_ready = false;
            if !record
                .status
                .gaps
                .iter()
                .any(|gap| gap == "runtime_coverage_degraded")
            {
                record.status.gaps.push("runtime_coverage_degraded".into());
            }
        }
        let mut status = record.status.clone();
        self.audit.annotate(&mut status);
        Ok(status)
    }
}

fn observed_target(target: CgroupTarget) -> ObservedCgroupTarget {
    ObservedCgroupTarget {
        registration_id: target.registration_id,
        kernel_boot_id: target.kernel_boot_id,
        hierarchy: target.hierarchy,
        cgroup_id: target.cgroup_id,
        root_level: target.root_level,
        include_descendants: target.include_descendants,
        file_view_generation: target.file_view_generation,
        additional_attributes: Some(CgroupAdditionalAttributes {
            kubernetes: KubernetesCgroupIdentity {
                pod_uid: target.pod_uid,
                container_id: target.container_id,
            },
        }),
    }
}

fn observed_binding(status: CgroupBindingStatus) -> CgroupBindingStatus<ObservedCgroupTarget> {
    CgroupBindingStatus {
        target: observed_target(status.target),
        binding_id: status.binding_id,
        policy_id: status.policy_id,
        policy_revision: status.policy_revision,
        coverage_mode: status.coverage_mode,
        superseded_by_binding_id: status.superseded_by_binding_id,
        generation: status.generation,
        state: status.state,
        policy_committed: status.policy_committed,
        coverage_ready: status.coverage_ready,
        audit_ready: status.audit_ready,
        gaps: status.gaps,
    }
}

fn observed_response(response: CgroupResponse) -> CgroupResponse {
    CgroupResponse::Observed(match response {
        CgroupResponse::Registered(target) => {
            ObservedCgroupResponse::Registered(observed_target(target))
        }
        CgroupResponse::Binding(status) => {
            ObservedCgroupResponse::Binding(observed_binding(status))
        }
        CgroupResponse::Bindings(statuses) if !statuses.is_empty() => {
            ObservedCgroupResponse::Bindings(statuses.into_iter().map(observed_binding).collect())
        }
        CgroupResponse::Detached(status) => {
            ObservedCgroupResponse::Detached(observed_binding(status))
        }
        other => return other,
    })
}

#[derive(Debug, Eq, PartialEq)]
enum Update {
    Retry,
    Install(Option<Uuid>),
}

fn check_update(
    records: &HashMap<Uuid, Record>,
    current: Option<u32>,
    policy: &CgroupPolicyRequest,
) -> Result<Update, RemoteError> {
    if let Some(record) = records.get(&policy.binding_id) {
        if record.status.target.registration_id != policy.registration_id {
            return Err(failure(
                "binding_conflict",
                "binding belongs to another registration",
            ));
        }
        if matches!(
            record.status.state,
            CgroupBindingState::Detached | CgroupBindingState::Superseded
        ) {
            return Err(failure(
                "binding_conflict",
                "terminal binding cannot be replayed",
            ));
        }
        if record.last_request == *policy {
            return Ok(Update::Retry);
        }
        return Err(failure(
            "binding_conflict",
            "a binding version is immutable; use a new binding ID",
        ));
    }
    let previous = records.values().find(|record| {
        record.status.target.registration_id == policy.registration_id
            && record.status.policy_committed
    });
    if let Some(previous) = previous {
        if previous.status.policy_id != policy.policy_id {
            return Err(failure(
                "binding_conflict",
                "single-binding mode: another logical policy is active",
            ));
        }
        if previous.status.policy_revision == policy.policy_revision {
            return Err(failure(
                "binding_conflict",
                "same revision must reuse its existing binding ID",
            ));
        }
    }
    // 已使用的版本在终态记录中仍受保护，不允许改新ID重新装旧内容。
    if records.values().any(|record| {
        record.status.target.registration_id == policy.registration_id
            && record.status.policy_id == policy.policy_id
            && record.status.policy_revision == policy.policy_revision
    }) {
        return Err(failure(
            "binding_conflict",
            "policy revision was already used",
        ));
    }
    if current != Some(policy.expected_generation) {
        return Err(failure("generation_conflict", "stale expected generation"));
    }
    Ok(Update::Install(
        previous.map(|record| record.status.binding_id),
    ))
}

fn check_detach(
    status: &CgroupBindingStatus,
    request: &agentsight_enforcement_protocol::CgroupDetachRequest,
) -> Result<bool, RemoteError> {
    if status.target.registration_id != request.registration_id
        || status.binding_id != request.binding_id
    {
        return Err(failure(
            "binding_conflict",
            "registration or binding mismatch",
        ));
    }
    if status.generation != request.expected_generation {
        return Err(failure("generation_conflict", "detach generation mismatch"));
    }
    Ok(!matches!(
        status.state,
        CgroupBindingState::Detached | CgroupBindingState::Superseded
    ))
}

fn guard_error(error: GuardError) -> RemoteError {
    let code = match &error {
        GuardError::Overlap => "scope_overlap",
        GuardError::Capacity(_) => "capacity_exceeded",
        GuardError::StaleGeneration => "generation_conflict",
        GuardError::NotFound => "not_found",
        GuardError::Identity(_) => "target_stale",
        GuardError::ObservationUnavailable(_) => "target_identity_unavailable",
        GuardError::InvalidFile(_) => "unsupported_policy",
        GuardError::Validation(_) => "invalid_request",
        GuardError::Io(_) => "file_view_unavailable",
        GuardError::Bpf(_) => "internal_error",
    };
    failure(code, error.to_string())
}
fn failure(code: &str, message: impl Into<String>) -> RemoteError {
    RemoteError {
        code: code.into(),
        message: message.into(),
    }
}
