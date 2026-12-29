//! 复用既有UDS分发，将cgroup和旧PID后端保持在同一服务入口。
use super::{CgroupProvider, CgroupRuntime, failure};

/// 唯一cgroup执行核心或其私有代理；旧PID后端不参与cgroup策略生命周期。
pub trait CgroupExecution: Send {
    /// 失败或响应未知时不得生成新绑定、回退PID或撤销原策略。
    fn execute(&mut self, request: CgroupRequest) -> Result<CgroupResponse, RemoteError>;
    /// 持有者空闲时有界处理审计；默认不触碰未接入的执行者。
    fn tick(&mut self) {}
}
impl<P: CgroupProvider> CgroupExecution for CgroupRuntime<P> {
    fn execute(&mut self, request: CgroupRequest) -> Result<CgroupResponse, RemoteError> {
        self.dispatch(request)
    }
    fn tick(&mut self) {
        self.refresh_audit();
        if let Some(sessions) = &mut self.sessions {
            sessions.tick();
            let live =
                |id| self.targets.contains_key(&id) && self.guard.verify_registration(id).is_ok();
            sessions.poll_carrier(&live, &mut |memory_id| {
                let mut candidates = self.targets.values().filter(|target| {
                    target.hierarchy == super::CgroupHierarchy::V1Memory
                        && target.cgroup_id.get() == memory_id
                });
                let target = candidates
                    .next()
                    .filter(|target| candidates.next().is_none() && live(target.registration_id))
                    .ok_or_else(|| {
                        failure(
                            "target_stale",
                            "no unique live memory registration for carrier",
                        )
                    })?;
                let view = self
                    .provider
                    .view(target)?
                    .session_root()
                    .map_err(super::guard_error)?;
                Ok((target.clone(), view))
            });
        }
    }
}
use crate::{BackendError, EnforcementBackend, SubscriberClass};
use agentsight_enforcement_protocol::{
    ApplyCredentialPolicy, ApplyPolicy, Binding, CgroupRequest, CgroupResponse, HealthStatus,
    RemoteError, ReplaceOutcome, ReplacePolicy, SecurityEvent, ViolationEvent,
};
use std::sync::mpsc::Receiver;
use std::sync::{Arc, Mutex};
use uuid::Uuid;

/// 一个业务核心供私有UDS与HTTP客户端使用，不改变旧PID订阅、更新和关闭语义。
pub struct CgroupBackend<B: ?Sized, P> {
    pid: Option<Arc<B>>,
    runtime: Mutex<P>,
}

impl<B: ?Sized, P> CgroupBackend<B, P> {
    /// 已完成对象/内核初始化的核心；不隐式开启serve或装载未知目标。
    pub fn new(pid: Arc<B>, runtime: P) -> Self {
        Self {
            pid: Some(pid),
            runtime: Mutex::new(runtime),
        }
    }

    /// Serve only the holder's cgroup operations, without loading a PID engine.
    pub fn without_pid(runtime: P) -> Self {
        Self {
            pid: None,
            runtime: Mutex::new(runtime),
        }
    }

    fn pid(&self) -> Result<&B, BackendError> {
        self.pid.as_deref().ok_or_else(|| {
            BackendError::UnsupportedEnvironment("PID backend disabled in cgroup-only mode".into())
        })
    }
}

impl<B: EnforcementBackend + ?Sized, P: CgroupExecution + 'static> EnforcementBackend
    for CgroupBackend<B, P>
{
    fn supports_pid_commands(&self) -> bool {
        self.pid
            .as_ref()
            .is_some_and(|pid| pid.supports_pid_commands())
    }
    fn health(&self) -> Result<HealthStatus, BackendError> {
        self.pid()?.health()
    }
    fn cgroup(&self, request: CgroupRequest) -> Result<CgroupResponse, RemoteError> {
        let mut runtime = self.runtime.lock().map_err(|_| {
            failure(
                "commit_indeterminate",
                "cgroup execution lock poisoned; reconcile before mutation",
            )
        })?;
        runtime.execute(request)
    }
    fn apply(&self, request: ApplyPolicy) -> Result<Binding, BackendError> {
        self.pid()?.apply(request)
    }
    fn apply_credential_policy(
        &self,
        request: ApplyCredentialPolicy,
    ) -> Result<Binding, BackendError> {
        self.pid()?.apply_credential_policy(request)
    }
    fn replace(&self, request: ReplacePolicy) -> Result<ReplaceOutcome, BackendError> {
        self.pid()?.replace(request)
    }
    fn detach(&self, binding_id: Uuid) -> Result<(), BackendError> {
        self.pid()?.detach(binding_id)
    }
    fn bindings(&self) -> Result<Vec<Binding>, BackendError> {
        self.pid()?.bindings()
    }
    fn subscribe(&self, id: Uuid, class: SubscriberClass) -> Receiver<ViolationEvent> {
        self.pid.as_ref().map_or_else(
            || std::sync::mpsc::channel().1,
            |pid| pid.subscribe(id, class),
        )
    }
    fn unsubscribe(&self, id: Uuid) {
        if let Some(pid) = &self.pid {
            pid.unsubscribe(id);
        }
    }
    fn record_required_delivery_loss(&self, count: u64) {
        if let Some(pid) = &self.pid {
            pid.record_required_delivery_loss(count);
        }
    }
    fn subscribe_security_events(&self) -> Receiver<SecurityEvent> {
        self.pid.as_ref().map_or_else(
            || std::sync::mpsc::channel().1,
            |pid| pid.subscribe_security_events(),
        )
    }
    fn record_security_delivery_loss(&self, count: u64) {
        if let Some(pid) = &self.pid {
            pid.record_security_delivery_loss(count);
        }
    }
    // 关闭旧PID逻辑不触碰cgroup有效记录；不能使用旧required订阅断连的回滚机制。
    fn shutdown(&self) -> Result<(), BackendError> {
        self.pid.as_ref().map_or(Ok(()), |pid| pid.shutdown())
    }
}
