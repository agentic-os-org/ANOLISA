//! 不依赖 BPF 的候选会话生命周期测试；测试替身不能作为执行验收。
use agentsight_enforcement_protocol::*;
use agentsight_enforcer::session_control::{SessionController, SessionKernel};
use std::collections::HashSet;
use uuid::Uuid;

#[path = "session_control/audit.rs"]
mod audit;

#[derive(Default)]
struct Kernel {
    ready: bool,
    pending: Vec<SessionAuditEvent>,
    audit_errors: u64,
    fail_counter: bool,
    fail_read: bool,
    destroyed: bool,
    now: u64,
    invalidated: HashSet<Uuid>,
    installs: usize,
    fail_install: bool,
    fail_invalidate: bool,
    default_disabled: std::cell::Cell<Option<Uuid>>,
}
fn err(code: &str) -> RemoteError {
    RemoteError {
        code: code.into(),
        message: "synthetic failure".into(),
    }
}
impl SessionKernel for Kernel {
    fn take_audit(&mut self) -> Result<Vec<SessionAuditEvent>, RemoteError> {
        if self.fail_read {
            return Err(err("read_failed"));
        }
        Ok(std::mem::take(&mut self.pending))
    }
    fn audit_error_count(&self) -> Result<u64, RemoteError> {
        if self.fail_counter {
            return Err(err("counter_failed"));
        }
        Ok(self.audit_errors)
    }
    fn capabilities(&self) -> SessionCapabilities {
        SessionCapabilities::default()
    }
    fn register(
        &mut self,
        registration_id: Uuid,
        key: Uuid,
    ) -> Result<SessionInstanceStatus, RemoteError> {
        Ok(SessionInstanceStatus {
            registration_id,
            instance_key: key,
            coverage_ready: self.ready,
            carrier_abi: SESSION_CARRIER_ABI,
        })
    }
    fn instance_ready(&self, _id: Uuid) -> bool {
        self.ready
    }
    fn instance_destroyed(&self, _: Uuid) -> bool {
        self.destroyed
    }
    fn invalidate(&mut self, request: &SessionPolicyRequest) -> Result<(), RemoteError> {
        if self.fail_invalidate {
            return Err(err("internal_error"));
        }
        self.invalidated.insert(request.authorization_id);
        Ok(())
    }
    fn disable_default_access(&self, id: Uuid) -> Result<(), RemoteError> {
        self.default_disabled.set(Some(id));
        Ok(())
    }
    fn install(
        &mut self,
        request: &SessionPolicyRequest,
        _deadline: Option<u64>,
    ) -> Result<(), RemoteError> {
        assert!(
            self.invalidated.contains(&request.authorization_id),
            "旧权限必须先失效"
        );
        if self.fail_install {
            return Err(err("unsupported_policy"));
        }
        self.installs += 1;
        self.invalidated.remove(&request.authorization_id);
        Ok(())
    }
    fn monotonic_ns(&self) -> Result<u64, RemoteError> {
        Ok(self.now)
    }
    fn deadline_ns(&self, until: u64) -> Result<u64, RemoteError> {
        if until <= self.now {
            return Err(err("invalid_request"));
        }
        Ok(until)
    }
}
fn setup() -> (SessionController<Kernel>, SessionInstanceStatus) {
    let mut controller = SessionController::new(Kernel {
        ready: true,
        ..Default::default()
    });
    let result = controller
        .dispatch(SessionOperation::RegisterInstance {
            registration_id: Uuid::new_v4(),
            instance_key: Uuid::new_v4(),
        })
        .unwrap();
    let SessionResponse::Instance(instance) = result else {
        panic!("instance expected");
    };
    (controller, instance)
}
fn request(instance: &SessionInstanceStatus, name: &str) -> SessionPolicyRequest {
    SessionPolicyRequest {
        registration_id: instance.registration_id,
        session_key: SessionKey(name.into()),
        authorization_id: Uuid::new_v4(),
        expected_version: 0,
        security_version: 1,
        lifetime: SessionLifetime::Deadline,
        valid_until_ms: Some(100),
        file_protection_policy: None,
        coverage_mode: CgroupCoverageMode::FileSyscalls,
    }
}
fn apply(
    controller: &mut SessionController<Kernel>,
    request: &SessionPolicyRequest,
) -> Result<SessionPolicyStatus, RemoteError> {
    let SessionResponse::Policy(status) =
        controller.dispatch(SessionOperation::Apply(request.clone()))?
    else {
        panic!("policy expected");
    };
    Ok(status)
}
fn get(controller: &mut SessionController<Kernel>, id: Uuid) -> SessionPolicyStatus {
    let SessionResponse::Policy(status) = controller
        .dispatch(SessionOperation::Get {
            authorization_id: id,
        })
        .unwrap()
    else {
        panic!("policy expected");
    };
    status
}

#[test]
fn failure_to_record_first_install_disables_default_access() {
    let (mut controller, instance) = setup();
    controller.kernel_mut().fail_invalidate = true;
    let req = request(&instance, "a");
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "commit_indeterminate"
    );
    assert_eq!(
        controller.kernel().default_disabled.get(),
        Some(instance.registration_id)
    );
    assert_eq!(controller.kernel().installs, 0);
}

#[test]
fn removed_admission_command_is_rejected() {
    let body = serde_json::json!({"command": "admit_unconfigured", "params": {
        "registration_id": Uuid::new_v4(), "session_key": "a", "authorization_id": Uuid::new_v4(),
    }});
    assert!(serde_json::from_value::<SessionOperation>(body).is_err());
}

#[test]
fn idempotent_apply_keeps_fixed_deadline_and_install_count() {
    let (mut controller, instance) = setup();
    let req = request(&instance, "a");
    let first = apply(&mut controller, &req).unwrap();
    assert!(first.coverage_ready);
    controller.kernel_mut().now = 50;
    let retry = apply(&mut controller, &req).unwrap();
    assert_eq!(first.deadline_ns, retry.deadline_ns);
    assert_eq!(controller.kernel().installs, 1);
}
#[test]
fn independent_sessions_keep_each_others_authorization() {
    let (mut controller, instance) = setup();
    let a = request(&instance, "a");
    let b = request(&instance, "b");
    apply(&mut controller, &a).unwrap();
    apply(&mut controller, &b).unwrap();
    controller
        .dispatch(SessionOperation::Revoke {
            authorization_id: b.authorization_id,
            expected_version: 1,
        })
        .unwrap();
    assert_eq!(
        get(&mut controller, a.authorization_id).state,
        SessionPolicyState::Enforced
    );
    assert_eq!(
        get(&mut controller, b.authorization_id).state,
        SessionPolicyState::Revoked
    );
}
#[test]
fn tightening_failure_blocks_only_the_affected_session() {
    let (mut controller, instance) = setup();
    let mut a = request(&instance, "a");
    let b = request(&instance, "b");
    apply(&mut controller, &a).unwrap();
    apply(&mut controller, &b).unwrap();
    a.expected_version = 1;
    a.security_version = 2;
    controller.kernel_mut().fail_install = true;
    assert_eq!(
        apply(&mut controller, &a).unwrap_err().code,
        "unsupported_policy"
    );
    let status = get(&mut controller, a.authorization_id);
    assert_eq!(status.state, SessionPolicyState::Blocked);
    assert!(!status.policy_committed && !status.coverage_ready);
    assert!(
        controller
            .kernel()
            .invalidated
            .contains(&a.authorization_id)
    );
    assert_eq!(
        get(&mut controller, b.authorization_id).state,
        SessionPolicyState::Enforced
    );
    assert_eq!(
        get(&mut controller, a.authorization_id)
            .request
            .security_version,
        2
    );
}
#[test]
fn stale_update_and_late_revoke_do_not_touch_latest_version() {
    let (mut controller, instance) = setup();
    let original = request(&instance, "a");
    apply(&mut controller, &original).unwrap();
    let mut updated = original.clone();
    updated.expected_version = 1;
    updated.security_version = 2;
    apply(&mut controller, &updated).unwrap();
    assert_eq!(
        apply(&mut controller, &original).unwrap_err().code,
        "generation_conflict"
    );
    assert_eq!(
        controller
            .dispatch(SessionOperation::Revoke {
                authorization_id: original.authorization_id,
                expected_version: 1
            })
            .unwrap_err()
            .code,
        "generation_conflict"
    );
    assert_eq!(
        get(&mut controller, original.authorization_id)
            .request
            .security_version,
        2
    );
}
#[test]
fn revoked_replay_does_not_resurrect_old_tasks() {
    let (mut controller, instance) = setup();
    let req = request(&instance, "a");
    apply(&mut controller, &req).unwrap();
    let revoke = SessionOperation::Revoke {
        authorization_id: req.authorization_id,
        expected_version: 1,
    };
    controller.dispatch(revoke.clone()).unwrap();
    controller.dispatch(revoke).unwrap();
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "binding_conflict"
    );
    let mut next = req;
    next.expected_version = 1;
    next.security_version = 2;
    assert_eq!(
        apply(&mut controller, &next).unwrap_err().code,
        "binding_conflict"
    );
    assert_eq!(
        get(&mut controller, next.authorization_id).state,
        SessionPolicyState::Revoked
    );
}
#[test]
fn expiry_keeps_identity_and_never_extends_on_replay() {
    let (mut controller, instance) = setup();
    let req = request(&instance, "a");
    apply(&mut controller, &req).unwrap();
    controller.kernel_mut().now = 100;
    let status = apply(&mut controller, &req).unwrap();
    assert_eq!(status.state, SessionPolicyState::Expired);
    assert!(!status.coverage_ready);
    assert_eq!(status.deadline_ns.as_deref(), Some("100"));
}
#[test]
fn instance_lifetime_is_explicit_and_destruction_is_terminal() {
    let (mut controller, instance) = setup();
    let mut req = request(&instance, "a");
    req.valid_until_ms = None;
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "invalid_request"
    );
    req.lifetime = SessionLifetime::Instance;
    req.valid_until_ms = Some(100);
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "invalid_request"
    );
    req.valid_until_ms = None;
    assert_eq!(apply(&mut controller, &req).unwrap().deadline_ns, None);
    controller.kernel_mut().now = u64::MAX;
    assert!(get(&mut controller, req.authorization_id).coverage_ready);
    controller.kernel_mut().ready = false;
    assert_eq!(
        get(&mut controller, req.authorization_id).state,
        SessionPolicyState::Degraded
    );
    assert!(controller.depends_on(instance.registration_id));
    controller.kernel_mut().destroyed = true;
    assert!(!controller.depends_on(instance.registration_id));
    let status = get(&mut controller, req.authorization_id);
    assert_eq!(status.state, SessionPolicyState::Revoked);
    assert!(status.gaps.contains(&"session_instance_destroyed".into()));
    assert!(!status.policy_committed && !status.coverage_ready);
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "target_stale"
    );
}

#[test]
fn recreated_session_never_reuses_old_authorization_or_key() {
    let (mut controller, instance) = setup();
    let old = request(&instance, "a");
    apply(&mut controller, &old).unwrap();
    controller
        .dispatch(SessionOperation::Revoke {
            authorization_id: old.authorization_id,
            expected_version: 1,
        })
        .unwrap();
    let mut next = request(&instance, "a");
    assert_eq!(
        apply(&mut controller, &next).unwrap_err().code,
        "binding_conflict"
    );
    next.session_key = SessionKey("new-a".into());
    assert!(apply(&mut controller, &next).unwrap().coverage_ready);
    assert_eq!(
        get(&mut controller, old.authorization_id).state,
        SessionPolicyState::Revoked
    );
}
#[test]
fn registration_cannot_be_rebound_even_after_runtime_exit() {
    let (mut controller, instance) = setup();
    let same = SessionOperation::RegisterInstance {
        registration_id: instance.registration_id,
        instance_key: instance.instance_key,
    };
    assert_eq!(
        controller.dispatch(same).unwrap(),
        SessionResponse::Instance(instance.clone())
    );
    let second = SessionOperation::RegisterInstance {
        registration_id: instance.registration_id,
        instance_key: Uuid::new_v4(),
    };
    assert_eq!(
        controller.dispatch(second.clone()).unwrap_err().code,
        "registration_conflict"
    );
    controller.kernel_mut().destroyed = true;
    assert_eq!(
        controller.dispatch(second).unwrap_err().code,
        "registration_conflict"
    );
    // 即使迟到的首次申请还没有授权记录，也不能换绑到新进程。
    assert_eq!(
        apply(&mut controller, &request(&instance, "late"))
            .unwrap_err()
            .code,
        "target_stale"
    );
    assert!(controller.kernel().invalidated.is_empty());
}

#[test]
fn unknown_instance_is_rejected_before_mutation() {
    let (mut controller, instance) = setup();
    let mut req = request(&instance, "a");
    req.registration_id = Uuid::new_v4();
    assert_eq!(apply(&mut controller, &req).unwrap_err().code, "not_found");
    assert!(controller.kernel().invalidated.is_empty());
}
#[test]
fn undelegated_or_unverified_instance_cannot_become_ready() {
    let (mut controller, instance) = setup();
    let req = request(&instance, "a");
    controller.kernel_mut().ready = false;
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "unsupported_environment"
    );
    controller.kernel_mut().ready = true;
    apply(&mut controller, &req).unwrap();
    controller.kernel_mut().ready = false;
    let status = get(&mut controller, req.authorization_id);
    assert_eq!(status.state, SessionPolicyState::Degraded);
    assert!(!status.coverage_ready);
}
#[test]
fn changed_same_version_and_legacy_wire_fields_are_rejected() {
    let (mut controller, instance) = setup();
    let mut req = request(&instance, "a");
    let first = apply(&mut controller, &req).unwrap();
    assert_eq!(first.request, req);
    req.valid_until_ms = Some(200);
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "generation_conflict"
    );
    assert_eq!(controller.kernel().installs, 1);
    let value = serde_json::to_value(SessionOperation::Apply(req)).unwrap();
    let mut legacy_grants = value.clone();
    legacy_grants["params"]["grants"] = serde_json::json!([]);
    assert!(serde_json::from_value::<SessionOperation>(legacy_grants).is_err());
    for field in ["root_pid", "assignment_epoch", "identity", "rules_digest"] {
        let mut legacy = value.clone();
        legacy["params"][field] = "legacy".into();
        assert!(serde_json::from_value::<SessionOperation>(legacy).is_err());
    }
}
#[test]
fn apply_and_list_require_registration_and_reject_runtime_ids() {
    let (_, instance) = setup();
    for operation in [
        SessionOperation::Apply(request(&instance, "a")),
        SessionOperation::List {
            registration_id: instance.registration_id,
        },
    ] {
        let body = serde_json::to_value(operation.clone()).unwrap();
        assert_eq!(
            body["params"]["registration_id"],
            instance.registration_id.to_string()
        );
        assert_eq!(
            serde_json::from_value::<SessionOperation>(body.clone()).unwrap(),
            operation
        );
        for field in ["instance_id", "runtime_instance_id"] {
            let mut legacy = body.clone();
            assert!(legacy["params"].get(field).is_none());
            legacy["params"][field] = Uuid::new_v4().to_string().into();
            assert!(serde_json::from_value::<SessionOperation>(legacy.clone()).is_err());
            legacy["params"]
                .as_object_mut()
                .unwrap()
                .remove("registration_id");
            assert!(serde_json::from_value::<SessionOperation>(legacy).is_err());
        }
        let mut missing = body.clone();
        missing["params"]
            .as_object_mut()
            .unwrap()
            .remove("registration_id");
        assert!(serde_json::from_value::<SessionOperation>(missing).is_err());
        let mut nil = body;
        nil["params"]["registration_id"] = Uuid::nil().to_string().into();
        assert!(
            serde_json::from_value::<SessionOperation>(nil)
                .unwrap()
                .validate()
                .is_err()
        );
    }
}

#[test]
fn full_is_not_silently_downgraded() {
    let (mut controller, instance) = setup();
    let mut req = request(&instance, "a");
    req.coverage_mode = CgroupCoverageMode::Full;
    assert_eq!(
        apply(&mut controller, &req).unwrap_err().code,
        "invalid_request"
    );
    assert_eq!(controller.kernel().installs, 0);
}
#[test]
fn bounded_records_never_evict_live_authorizations() {
    let (mut controller, instance) = setup();
    for index in 0..MAX_INSTANCE_SESSIONS {
        apply(&mut controller, &request(&instance, &format!("a{index}"))).unwrap();
    }
    assert_eq!(
        apply(&mut controller, &request(&instance, "overflow"))
            .unwrap_err()
            .code,
        "capacity_exceeded"
    );
    assert_eq!(
        controller.kernel().default_disabled.get(),
        Some(instance.registration_id)
    );
    let SessionResponse::Policies(statuses) = controller
        .dispatch(SessionOperation::List {
            registration_id: instance.registration_id,
        })
        .unwrap()
    else {
        panic!("list expected");
    };
    assert_eq!(statuses.len(), MAX_INSTANCE_SESSIONS);
    assert!(statuses.iter().all(|status| status.coverage_ready));
}
#[test]
fn session_key_hashes_exact_bytes_and_rejects_invalid_keys() {
    let a = SessionKey("a".into()).digest().unwrap();
    assert_eq!(
        a.map(|byte| format!("{byte:02x}")).concat(),
        "5dacff4e83e89fd25a28950a1d0264079d74fb55b466e48631571c805a7e0525"
    );
    assert_ne!(a, SessionKey("a ".into()).digest().unwrap());
    for key in ["".into(), " \t".into(), "a\0b".into(), "é".repeat(129)] {
        assert!(SessionKey(key).digest().is_err());
    }
}
#[test]
fn original_container_dependency_remains_until_explicit_session_end() {
    let (mut controller, instance) = setup();
    let req = request(&instance, "a");
    apply(&mut controller, &req).unwrap();
    assert!(controller.depends_on(instance.registration_id));
    controller
        .dispatch(SessionOperation::Revoke {
            authorization_id: req.authorization_id,
            expected_version: 1,
        })
        .unwrap();
    assert!(!controller.depends_on(instance.registration_id));
}
