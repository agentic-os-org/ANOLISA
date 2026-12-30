#[cfg(test)]
include!(concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../fixtures/policy.rs"
));

use asc_policy_types::Validate;
use asc_policy_types::binding::BindingScope;
use asc_policy_types::binding::{BindingStatus, BindingView, PreparedBinding};
use asc_policy_types::policy::PreparedPolicy;

const COMPLETE_BINDING: &str = include_str!("fixtures/prepared-binding.json");

fn prepared_binding() -> PreparedBinding {
    serde_json::from_str(COMPLETE_BINDING).expect("complete Binding fixture must deserialize")
}

#[test]
fn complete_binding_round_trips_and_validates_as_one_boundary_document() {
    let expected: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    let binding = prepared_binding();

    binding.validate().unwrap();
    assert_eq!(binding.binding_revision.get(), 7);
    assert_eq!(binding.policy.revision.get(), 1);
    assert_eq!(
        binding.scope.instance.process().unwrap().start_time,
        987_654
    );
    assert_eq!(serde_json::to_value(binding).unwrap(), expected);
}

#[test]
fn scope_requires_an_explicit_supported_selector_including_inside_bindings() {
    let complete: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    for selector in [
        None,
        Some(serde_json::Value::Null),
        Some(serde_json::json!({
            "kind": "legacy_execution_domain",
            "executionDomainId": "legacy-domain"
        })),
    ] {
        let mut binding = complete.clone();
        if let Some(selector) = selector {
            binding["scope"]["selector"] = selector;
        } else {
            binding["scope"].as_object_mut().unwrap().remove("selector");
        }
        assert!(serde_json::from_value::<BindingScope>(binding["scope"].clone()).is_err());
        assert!(serde_json::from_value::<PreparedBinding>(binding).is_err());
    }
}

#[test]
fn binding_scope_contains_provenance_instance_and_rejects_removed_fields() {
    let complete: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    let pid = serde_json::json!({
        "scopeId": complete["scope"]["scopeId"],
        "process": complete["scope"]["process"],
        "selector": {"kind": "pid", "pid":4242},
    });
    let host = serde_json::json!({
        "scopeId": complete["scope"]["scopeId"],
        "cgroup": {"bootId":complete["scope"]["process"]["bootId"], "hierarchy":"unified_v2", "cgroupId":99},
        "selector": {"kind":"cgroup_id", "cgroupId":99},
    });
    for expected in [&pid, &host] {
        let scope: BindingScope = serde_json::from_value(expected.clone()).unwrap();
        scope.validate().unwrap();
        assert_eq!(&serde_json::to_value(scope).unwrap(), expected);
    }
    let mut mixed = pid;
    mixed["selector"] = host["selector"].clone();
    assert!(
        serde_json::from_value::<BindingScope>(mixed)
            .unwrap()
            .validate()
            .is_err()
    );
    for (key, value) in [
        (
            "template",
            serde_json::json!({"kind":"execution_domain", "lifetime":{"expiresAt":"2030-01-01T00:00:00Z"}}),
        ),
        (
            "templateDigest",
            serde_json::json!(
                "sha256:0000000000000000000000000000000000000000000000000000000000000000"
            ),
        ),
    ] {
        let mut binding = complete.clone();
        binding["scope"][key] = value;
        assert!(serde_json::from_value::<BindingScope>(binding["scope"].clone()).is_err());
        assert!(serde_json::from_value::<PreparedBinding>(binding).is_err());
    }
}

#[test]
fn policy_round_trips_without_template_digest_and_rejects_the_removed_field() {
    let complete: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    let policy: PreparedPolicy = serde_json::from_value(complete["policy"].clone()).unwrap();
    policy.validate().unwrap();
    let encoded = serde_json::to_value(policy).unwrap();
    assert_eq!(encoded, complete["policy"]);
    assert!(encoded.get("templateDigest").is_none());
    assert_eq!(encoded.as_object().unwrap().len(), 4);

    for digest in [
        serde_json::json!(
            "sha256:0000000000000000000000000000000000000000000000000000000000000000"
        ),
        serde_json::Value::Null,
    ] {
        let mut legacy = complete.clone();
        legacy["policy"]["templateDigest"] = digest;
        assert!(serde_json::from_value::<PreparedPolicy>(legacy["policy"].clone()).is_err());
        assert!(serde_json::from_value::<PreparedBinding>(legacy).is_err());
    }
}

#[test]
fn binding_validation_rejects_invalid_embedded_template() {
    let mut binding = prepared_binding();
    binding.policy.template = file_policy(vec!["relative".into()]);
    assert_eq!(
        binding.validate().unwrap_err().path,
        "policy.template.rules[0].target.path"
    );
}

#[test]
fn binding_validation_addresses_invalid_scope_fields() {
    let mut binding: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    binding["scope"]["selector"]["pid"] = serde_json::json!(0);
    let binding: PreparedBinding = serde_json::from_value(binding).unwrap();

    let error = binding.validate().unwrap_err();
    assert_eq!(error.path, "scope.selector.pid");
}

#[test]
fn binding_view_exposes_status_without_duplicate_spec_identity() {
    let spec = prepared_binding();
    let view = BindingView {
        status: BindingStatus::PendingApply.into(),
        spec,
    };

    view.validate().unwrap();
    let wire = serde_json::to_value(&view).unwrap();
    assert!(wire.get("lifecycle").is_none());
    assert_eq!(wire["status"], serde_json::json!({"phase":"PENDING_APPLY"}));
    assert!(wire["spec"].get("desiredState").is_none());
    assert_eq!(serde_json::from_value::<BindingView>(wire).unwrap(), view);
}

#[test]
fn binding_lifecycle_separates_new_requests_from_worker_transitions() {
    let spec = prepared_binding();
    let pending_apply = BindingStatus::PendingApply;
    assert_eq!(spec.binding_revision.get(), 7);
    assert!(pending_apply.complete_reconcile().is_err());

    let applying = pending_apply.start_reconcile().unwrap();
    pending_apply.validate_successor(applying).unwrap();
    assert_eq!(applying, BindingStatus::Applying);

    let retry_apply = applying.retry_reconcile().unwrap();
    applying.validate_successor(retry_apply).unwrap();
    assert_eq!(retry_apply, BindingStatus::PendingApply);
    let applying = retry_apply.start_reconcile().unwrap();
    let apply_failed = applying.fail_reconcile().unwrap();
    assert_eq!(apply_failed, BindingStatus::ApplyFailed);

    let retried_apply = apply_failed.request_apply().unwrap();
    assert_eq!(retried_apply, BindingStatus::PendingApply);
    assert!(apply_failed.validate_successor(retried_apply).is_err());
    let applying = retried_apply.start_reconcile().unwrap();
    let ready = applying.complete_reconcile().unwrap();
    assert_eq!(ready, BindingStatus::Ready);
    assert_eq!(
        ready.request_apply().unwrap(),
        ready,
        "an identical PUT after successful Apply is idempotent"
    );

    let pending_delete = ready.request_delete();
    assert_eq!(pending_delete, BindingStatus::PendingDelete);
    assert!(ready.validate_successor(pending_delete).is_err());
    let deleting = pending_delete.start_reconcile().unwrap();
    assert_eq!(deleting, BindingStatus::Deleting);
    assert!(deleting.request_apply().is_err());
    assert_eq!(applying.request_delete(), BindingStatus::PendingDelete);
    assert!(BindingStatus::PendingDelete.request_apply().is_err());
    assert!(BindingStatus::DeleteFailed.request_apply().is_err());
    assert!(BindingStatus::Deleted.request_apply().is_err());

    let retry_delete = deleting.retry_reconcile().unwrap();
    assert_eq!(retry_delete, BindingStatus::PendingDelete);
    let deleting = retry_delete.start_reconcile().unwrap();
    let delete_failed = deleting.fail_reconcile().unwrap();
    assert_eq!(delete_failed, BindingStatus::DeleteFailed);

    let retried_delete = delete_failed.request_delete();
    assert_eq!(retried_delete, BindingStatus::PendingDelete);
    assert!(delete_failed.validate_successor(retried_delete).is_err());
    let deleted = retried_delete
        .start_reconcile()
        .unwrap()
        .complete_reconcile()
        .unwrap();
    assert_eq!(deleted, BindingStatus::Deleted);
    assert_eq!(deleted.request_delete(), deleted);
}

#[test]
fn delete_admission_is_total_and_preserves_existing_delete_intent() {
    use BindingStatus::{
        ApplyFailed, Applying, DeleteFailed, Deleted, Deleting, PendingApply, PendingDelete, Ready,
    };
    for state in [PendingApply, Applying, Ready, ApplyFailed, DeleteFailed] {
        assert_eq!(state.request_delete(), PendingDelete);
    }
    for state in [PendingDelete, Deleting, Deleted] {
        assert_eq!(state.request_delete(), state);
    }
}

#[test]
fn removed_legacy_fields_and_unknown_fields_are_rejected() {
    let complete: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    for retired in [
        serde_json::json!(false),
        serde_json::json!(true),
        serde_json::Value::Null,
    ] {
        let mut policy = complete.clone();
        policy["policy"]["retired"] = retired.clone();
        assert!(serde_json::from_value::<PreparedPolicy>(policy["policy"].clone()).is_err());
        assert!(serde_json::from_value::<PreparedBinding>(policy).is_err());

        let mut scope = complete.clone();
        scope["scope"]["retired"] = retired;
        assert!(serde_json::from_value::<BindingScope>(scope["scope"].clone()).is_err());
        assert!(serde_json::from_value::<PreparedBinding>(scope).is_err());
    }

    for legacy_id in [serde_json::json!("legacy-domain"), serde_json::Value::Null] {
        let mut legacy: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
        legacy["executionDomainId"] = legacy_id;
        assert!(serde_json::from_value::<PreparedBinding>(legacy).is_err());
    }

    let mut unknown: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    unknown["unexpected"] = serde_json::json!(true);
    assert!(serde_json::from_value::<PreparedBinding>(unknown).is_err());

    let mut lifecycle_inside_spec: serde_json::Value =
        serde_json::from_str(COMPLETE_BINDING).unwrap();
    lifecycle_inside_spec["desiredState"] = serde_json::json!("READY");
    assert!(serde_json::from_value::<PreparedBinding>(lifecycle_inside_spec).is_err());
}

#[test]
fn snapshots_reject_unknown_fields_at_every_embedding_boundary() {
    let complete: serde_json::Value = serde_json::from_str(COMPLETE_BINDING).unwrap();
    for unknown in [serde_json::json!({"extra": 1}), serde_json::Value::Null] {
        let mut legacy = complete.clone();
        legacy["policy"]["unknownField"] = unknown;
        assert!(serde_json::from_value::<PreparedPolicy>(legacy["policy"].clone()).is_err());
        let scope = serde_json::json!({
            "scopeId": "assignment", "selector": complete["scope"]["selector"],
            "status": "ACTIVE", "policySnapshots": [legacy["policy"].clone()]
        });
        assert!(serde_json::from_value::<asc_policy_types::scope::PreparedScope>(scope).is_err());
        assert!(serde_json::from_value::<PreparedBinding>(legacy).is_err());
    }
}

#[test]
fn scheduling_rejection_allows_only_corresponding_pending_failure() {
    use BindingStatus::{ApplyFailed, DeleteFailed, PendingApply, PendingDelete};
    PendingApply.validate_successor(ApplyFailed).unwrap();
    PendingDelete.validate_successor(DeleteFailed).unwrap();
    assert!(PendingApply.validate_successor(DeleteFailed).is_err());
    assert!(PendingDelete.validate_successor(ApplyFailed).is_err());
}

#[test]
fn only_a_cgroup_binding_may_carry_an_exact_session_id() {
    let mut process = prepared_binding().scope;
    process.session_id = Some("A".into());
    assert!(process.validate().is_err());
    let mut value = serde_json::json!({
        "scopeId": process.scope_id,
        "selector": {"kind":"cgroup_id", "cgroupId":42},
        "cgroup": {"bootId":"10101010-1010-4010-8010-101010101010", "hierarchy":"unified_v2", "cgroupId":42},
        "sessionId": "A/team 1",
    });
    let scope: BindingScope = serde_json::from_value(value.clone()).unwrap();
    scope.validate().unwrap();
    assert_eq!(serde_json::to_value(scope).unwrap(), value);
    let limit = "é".repeat(128);
    value["sessionId"] = limit.clone().into();
    let scope: BindingScope = serde_json::from_value(value.clone()).unwrap();
    scope.validate().unwrap();
    let oversized = format!("{limit}a");
    for invalid in ["", "  ", "a\nb", "a\0", "\t", &oversized] {
        value["sessionId"] = invalid.into();
        let scope: BindingScope = serde_json::from_value(value.clone()).unwrap();
        assert!(scope.validate().is_err());
    }
}

#[test]
fn a_skipped_statement_does_not_create_a_binding_or_leak_to_another_session() {
    use asc_policy_types::policy::DeploymentSelection;
    let mut policy = prepared_binding().policy;
    let selection: DeploymentSelection = serde_json::from_value(serde_json::json!({
        "backend": "actPlane",
        "statementIds": ["base", "a"],
        "sessionIds": {"a": "A"},
        "skipped": [
            {"statementId": "base-omit", "code": "UNSUPPORTED_EFFECT"},
            {"statementId": "a-omit", "code": "UNSUPPORTED_EFFECT", "sessionId": "A"},
            {"statementId": "b-omit", "code": "UNSUPPORTED_EFFECT", "sessionId": "B"}
        ]
    }))
    .unwrap();
    assert!(selection.single_session_id().is_err());
    policy.deployment = Some(selection);
    assert!(policy.for_session(Some("B")).is_none());
    for (session, id) in [(None, "base"), (Some("A"), "a")] {
        let group = policy.for_session(session).unwrap().deployment.unwrap();
        assert_eq!(group.single_session_id().unwrap(), session);
        assert_eq!(group.statement_ids, [id.to_owned()].into());
        assert_eq!(group.skipped.len(), 1);
        assert_eq!(group.skipped[0].statement_id, format!("{id}-omit"));
    }
}

#[test]
fn container_scope_rejects_mixed_subjects_and_fences_kernel_identity() {
    let mut spec = serde_json::to_value(prepared_binding()).unwrap();
    let scope = &mut spec["scope"];
    let uid = "138579a1-c374-472d-8418-d860c751e5cf";
    scope["selector"] = serde_json::json!({"kind":"kubernetes_container_cgroup","podUid":uid,"containerName":"agent"});
    scope["kubernetesContainerCgroup"] = serde_json::json!({"podUid":uid,"containerName":"agent","containerId":format!("containerd://{}","a".repeat(64)),
        "bootId":"10101010-1010-4010-8010-101010101010","hierarchy":"memory_v1","cgroupId":u64::MAX});
    assert!(serde_json::from_value::<PreparedBinding>(spec.clone()).is_err());
    spec["scope"].as_object_mut().unwrap().remove("process");
    let binding: PreparedBinding = serde_json::from_value(spec.clone()).unwrap();
    binding.validate().unwrap();
    let legacy = spec["scope"]
        .as_object_mut()
        .unwrap()
        .remove("kubernetesContainerCgroup")
        .unwrap();
    spec["scope"]["cgroup"] = legacy;
    assert_eq!(serde_json::to_value(binding).unwrap(), spec);
    for (field, value) in [
        ("containerName", serde_json::json!("other")),
        ("cgroupId", serde_json::json!(1)),
        ("containerId", serde_json::json!("containerd://abcd")),
    ] {
        let mut wrong = spec.clone();
        wrong["scope"]["cgroup"][field] = value;
        assert!(
            serde_json::from_value::<PreparedBinding>(wrong)
                .unwrap()
                .validate()
                .is_err()
        );
    }
}
