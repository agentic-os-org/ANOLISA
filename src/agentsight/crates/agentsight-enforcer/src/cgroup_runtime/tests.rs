//! 单Binding生命周期的决策回归；内核拒绝由独立真机夹具验证。
use super::*;
use agentsight_enforcement_protocol::{
    CgroupDetachRequest, CgroupId, FileProtectionPolicy, PolicyMode,
};

pub(super) fn record() -> Record {
    let target = CgroupTarget {
        registration_id: Uuid::new_v4(),
        kernel_boot_id: Uuid::new_v4(),
        pod_uid: Uuid::new_v4(),
        container_id: "fixture".into(),
        hierarchy: CgroupHierarchy::V1Memory,
        cgroup_id: CgroupId::new(42).unwrap(),
        root_level: 2,
        include_descendants: true,
        file_view_generation: 1,
    };
    let request = CgroupPolicyRequest { coverage_mode: Default::default(), registration_id: target.registration_id, binding_id: Uuid::new_v4(),
        policy_id: "policy-A".into(), policy_revision: "revision-1".into(), expected_generation: 0,
        policy_mode: PolicyMode::Enforce, file_view_generation: None,
        file_protection_policy: serde_json::from_value::<FileProtectionPolicy>(serde_json::json!({
            "version":1,"topology_mode":"static_at_apply","targets":[{"path":"/file","kind":"exact_file",
            "protections":{"read":true,"ordinary_write":false,"delete":false},"exclusions":[]}]})).unwrap() };
    Record {
        status: CgroupBindingStatus {
            target,
            binding_id: request.binding_id,
            policy_id: request.policy_id.clone(),
            policy_revision: request.policy_revision.clone(),
            coverage_mode: request.coverage_mode,
            generation: 1,
            state: CgroupBindingState::Enforced,
            superseded_by_binding_id: None,
            policy_committed: true,
            coverage_ready: true,
            audit_ready: false,
            gaps: vec!["audit_unavailable".into()],
        },
        last_request: request,
        transaction_id: Uuid::nil(),
    }
}

#[test]
fn successful_retry_keeps_original_expected_generation_and_returns_live_state() {
    let old = record();
    let request = old.last_request.clone();
    let records = HashMap::from([(request.binding_id, old)]);
    assert_eq!(
        check_update(&records, Some(1), &request).unwrap(),
        Update::Retry
    );
    assert_eq!(records[&request.binding_id].status.generation, 1);
}

#[test]
fn coverage_mode_change_requires_a_new_binding_version() {
    let old = record();
    let mut request = old.last_request.clone();
    let id = request.binding_id;
    let records = HashMap::from([(id, old)]);
    request.coverage_mode = CgroupCoverageMode::FileSyscalls;
    assert_eq!(
        check_update(&records, Some(1), &request).unwrap_err().code,
        "binding_conflict"
    );
    assert_eq!(records[&id].status.coverage_mode, CgroupCoverageMode::Full);
    request.binding_id = Uuid::new_v4();
    request.policy_revision = "scoped-new".into();
    request.expected_generation = 1;
    assert_eq!(
        check_update(&records, Some(1), &request).unwrap(),
        Update::Install(Some(id))
    );
}

#[test]
fn new_binding_same_policy_can_replace_without_detaching_old() {
    let old = record();
    let id = old.status.binding_id;
    let mut next = old.last_request.clone();
    next.binding_id = Uuid::new_v4();
    next.policy_revision = "revision-2".into();
    next.expected_generation = 1;
    let records = HashMap::from([(id, old)]);
    assert_eq!(
        check_update(&records, Some(1), &next).unwrap(),
        Update::Install(Some(id))
    );
    // 准备检查无副作用；尚未成功内核提交前原策略状态保持。
    assert!(records[&id].status.policy_committed && records[&id].status.coverage_ready);
    next.expected_generation = 0;
    assert_eq!(
        check_update(&records, Some(1), &next).unwrap_err().code,
        "generation_conflict"
    );
    assert_eq!(records[&id].status.state, CgroupBindingState::Enforced);
}

#[test]
fn distinct_logical_policy_and_changed_existing_version_are_conflicts() {
    let old = record();
    let id = old.status.binding_id;
    let mut next = old.last_request.clone();
    let records = HashMap::from([(id, old)]);
    next.policy_revision = "changed".into();
    assert_eq!(
        check_update(&records, Some(1), &next).unwrap_err().code,
        "binding_conflict"
    );
    next.binding_id = Uuid::new_v4();
    next.policy_id = "policy-B".into();
    next.expected_generation = 1;
    assert_eq!(
        check_update(&records, Some(1), &next).unwrap_err().code,
        "binding_conflict"
    );
    assert!(records[&id].status.policy_committed);
}

#[test]
fn old_terminal_detach_does_not_request_kernel_change_or_erase_replacement() {
    let mut old = record();
    let request = CgroupDetachRequest {
        registration_id: old.status.target.registration_id,
        binding_id: old.status.binding_id,
        expected_generation: 1,
    };
    let replacement = Uuid::new_v4();
    old.status.state = CgroupBindingState::Superseded;
    old.status.policy_committed = false;
    old.status.coverage_ready = false;
    old.status.superseded_by_binding_id = Some(replacement);
    assert!(!check_detach(&old.status, &request).unwrap());
    old.status.state = CgroupBindingState::Detached;
    assert!(!check_detach(&old.status, &request).unwrap());
    assert_eq!(old.status.superseded_by_binding_id, Some(replacement));
    let mut stale = request;
    stale.expected_generation = 2;
    assert_eq!(
        check_detach(&old.status, &stale).unwrap_err().code,
        "generation_conflict"
    );
}

#[test]
fn terminal_revision_cannot_be_resurrected_using_a_new_binding_id() {
    let mut old = record();
    let id = old.status.binding_id;
    let mut request = old.last_request.clone();
    old.status.state = CgroupBindingState::Detached;
    old.status.policy_committed = false;
    let records = HashMap::from([(id, old)]);
    assert_eq!(
        check_update(&records, Some(1), &request).unwrap_err().code,
        "binding_conflict"
    );
    request.binding_id = Uuid::new_v4();
    request.expected_generation = 1;
    assert_eq!(
        check_update(&records, Some(1), &request).unwrap_err().code,
        "binding_conflict"
    );
    request.policy_revision = "fresh".into();
    assert_eq!(
        check_update(&records, Some(1), &request).unwrap(),
        Update::Install(None)
    );
}

#[test]
fn active_detach_requires_matching_instance_binding_and_generation() {
    let old = record();
    let mut request = CgroupDetachRequest {
        registration_id: old.status.target.registration_id,
        binding_id: old.status.binding_id,
        expected_generation: 1,
    };
    assert!(check_detach(&old.status, &request).unwrap());
    request.binding_id = Uuid::new_v4();
    assert_eq!(
        check_detach(&old.status, &request).unwrap_err().code,
        "binding_conflict"
    );
}
