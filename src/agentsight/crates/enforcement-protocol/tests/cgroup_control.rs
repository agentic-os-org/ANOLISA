//! 增量 cgroup 命令的真实 JSON 帧及输入边界，不依赖任何内核权限。
use agentsight_enforcement_protocol::*;
use std::io::BufReader;
use uuid::Uuid;

fn policy() -> CgroupPolicyRequest {
    CgroupPolicyRequest {
        registration_id: Uuid::new_v4(),
        binding_id: Uuid::new_v4(),
        file_view_generation: None,
        policy_id: "file-policy".into(),
        policy_revision: "revision-1".into(),
        expected_generation: 0,
        policy_mode: PolicyMode::Enforce,
        coverage_mode: Default::default(),
        file_protection_policy: FileProtectionPolicy {
            version: 1,
            topology_mode: FileProtectionTopologyMode::StaticAtApply,
            targets: vec![FileProtectionTarget {
                path: "/workspace/secret".into(),
                kind: FileProtectionTargetKind::ExactFile,
                protections: FileProtections {
                    read: true,
                    ordinary_write: false,
                    delete: false,
                },
                exclusions: vec![],
            }],
        },
    }
}

#[test]
fn cgroup_extension_round_trips_without_changing_outer_version() {
    let commands = [
        CgroupOperation::GetCapabilities,
        CgroupOperation::GetCgroupAudit {
            after_sequence: 0,
            limit: 64,
        },
        CgroupOperation::ApplyCgroupFilePolicy(policy()),
        CgroupOperation::GetBinding {
            binding_id: Uuid::new_v4(),
        },
        CgroupOperation::ListBindings,
        CgroupOperation::DetachCgroupFilePolicy(CgroupDetachRequest {
            registration_id: Uuid::new_v4(),
            binding_id: Uuid::new_v4(),
            expected_generation: 1,
        }),
        CgroupOperation::ReleaseCgroupTarget {
            registration_id: Uuid::new_v4(),
        },
    ];
    for operation in commands {
        let request = Request::new(Command::Cgroup(CgroupRequest::new(operation)));
        assert_eq!(request.protocol_version, 5);
        let mut frame = Vec::new();
        write_frame(&mut frame, &request).unwrap();
        assert_eq!(
            read_frame::<_, Request>(&mut BufReader::new(frame.as_slice())).unwrap(),
            Some(request)
        );
    }
}

fn observed_params() -> serde_json::Value {
    serde_json::json!({
        "kernel_boot_id": Uuid::new_v4(),
        "hierarchy": "v1_memory",
        "cgroup_id": "18446744073709551615",
        "root_level": 4,
        "additional_attributes": {
            "kubernetes": {
                "pod_uid": Uuid::new_v4(),
                "container_id": format!("containerd://{}", "ab".repeat(32))
            }
        }
    })
}

#[test]
fn observed_registration_distinguishes_common_and_kubernetes_validation() {
    let params = observed_params();
    let request: CgroupRequest = serde_json::from_value(serde_json::json!({"operation": {
        "command": "register_observed_cgroup_target", "params": params
    }}))
    .unwrap();
    request.validate().unwrap();
    let CgroupOperation::RegisterObservedCgroupTarget(request) = request.operation else {
        panic!("wrong observed registration operation");
    };
    assert_eq!(request.cgroup_id.get(), u64::MAX);
    assert!(!request.kubernetes_identity().unwrap().pod_uid.is_nil());

    let mut standalone = params.clone();
    standalone
        .as_object_mut()
        .unwrap()
        .remove("additional_attributes");
    let request: ObservedCgroupRegistrationRequest =
        serde_json::from_value(standalone.clone()).unwrap();
    request.validate().unwrap();
    assert!(matches!(
        request.kubernetes_identity(),
        Err(CgroupValidationError::MissingKubernetesIdentity)
    ));
    standalone["pod_uid"] = Uuid::new_v4().to_string().into();
    assert!(serde_json::from_value::<ObservedCgroupRegistrationRequest>(standalone).is_err());

    let mut missing = params.clone();
    missing["additional_attributes"]["kubernetes"]
        .as_object_mut()
        .unwrap()
        .remove("container_id");
    assert!(serde_json::from_value::<ObservedCgroupRegistrationRequest>(missing).is_err());
    let mut wrong_level = params.clone();
    wrong_level["root_level"] = 4096.into();
    assert!(
        serde_json::from_value::<ObservedCgroupRegistrationRequest>(wrong_level)
            .unwrap()
            .validate()
            .is_err()
    );
    let mut number = params;
    number["cgroup_id"] = u64::MAX.into();
    assert!(serde_json::from_value::<ObservedCgroupRegistrationRequest>(number).is_err());
}

#[test]
fn observed_registration_validates_optional_container_names() {
    let mut params = observed_params();
    for name in ["0", "agent-1", &"a".repeat(63)] {
        params["additional_attributes"]["kubernetes"]["container_name"] = name.into();
        let request: ObservedCgroupRegistrationRequest =
            serde_json::from_value(params.clone()).unwrap();
        let identity = request.kubernetes_identity().unwrap();
        assert_eq!(identity.container_name.as_deref(), Some(name));
        assert_eq!(serde_json::to_value(request).unwrap(), params);
    }
    for name in ["", "-a", "a-", "A", "a.b", "a_b", "aé1", &"a".repeat(64)] {
        params["additional_attributes"]["kubernetes"]["container_name"] = name.into();
        let request: ObservedCgroupRegistrationRequest =
            serde_json::from_value(params.clone()).unwrap();
        assert_eq!(
            request.validate(),
            Err(CgroupValidationError::InvalidContainerName),
            "{name:?}"
        );
    }
}

#[test]
fn observed_registration_and_binding_share_the_target_shape() {
    let mut target = observed_params();
    target["registration_id"] = Uuid::new_v4().to_string().into();
    target["file_view_generation"] = 1.into();
    target["include_descendants"] = true.into();
    let payload: ObservedCgroupTarget = serde_json::from_value(target.clone()).unwrap();
    payload.validate().unwrap();
    let registered = CgroupResponse::Observed(ObservedCgroupResponse::Registered(payload));
    let wire = serde_json::json!({"response":"registered", "data":target});
    assert_eq!(serde_json::to_value(&registered).unwrap(), wire);
    assert_eq!(
        serde_json::from_value::<CgroupResponse>(wire).unwrap(),
        registered
    );

    let wire = serde_json::json!({"response":"binding", "data":{
        "target": target, "binding_id": Uuid::new_v4(), "policy_id": "policy",
        "policy_revision": "revision", "generation": 1, "state": "enforced",
        "policy_committed": true, "coverage_ready": true, "audit_ready": false, "gaps": []
    }});
    let binding: CgroupResponse = serde_json::from_value(wire.clone()).unwrap();
    assert!(matches!(
        &binding,
        CgroupResponse::Observed(ObservedCgroupResponse::Binding(_))
    ));
    assert_eq!(serde_json::to_value(binding).unwrap(), wire);
}

#[test]
fn unknown_fields_and_pid_sentinel_are_rejected() {
    let mut payload = serde_json::to_value(policy()).unwrap();
    payload["root_pid"] = 0.into();
    assert!(serde_json::from_value::<CgroupPolicyRequest>(payload).is_err());
    let mut request =
        serde_json::to_value(CgroupRequest::new(CgroupOperation::GetCapabilities)).unwrap();
    request["fd_count"] = 1.into();
    assert!(serde_json::from_value::<CgroupRequest>(request).is_err());
}

#[test]
fn cgroup_request_has_no_inner_version_and_rejects_old_numbered_shapes() {
    let request = CgroupRequest::new(CgroupOperation::GetCapabilities);
    let value = serde_json::to_value(&request).unwrap();
    assert_eq!(
        value,
        serde_json::json!({"operation":{"command":"get_capabilities"}})
    );
    request.validate().unwrap();
    for version in [1, 2, 3] {
        let mut old = value.clone();
        old["version"] = version.into();
        assert!(serde_json::from_value::<CgroupRequest>(old).is_err());
    }
}

#[test]
fn rejects_invalid_policy_without_silent_narrowing() {
    let original = policy();
    original.validate().unwrap();
    let mut invalid = original.clone();
    invalid.registration_id = Uuid::nil();
    assert!(invalid.validate().is_err());
    let mut invalid = original.clone();
    invalid.policy_mode = PolicyMode::Observe;
    assert!(invalid.validate().is_err());
    let mut invalid = original.clone();
    invalid.policy_revision.clear();
    assert!(invalid.validate().is_err());
    let mut invalid = original.clone();
    invalid.file_protection_policy.targets.clear();
    assert!(invalid.validate().is_err());
    let mut invalid = original.clone();
    invalid.file_protection_policy.version = 2;
    assert!(invalid.validate().is_err());
    for path in ["relative", "/bad\0path", "/bad\npath"] {
        let mut invalid = original.clone();
        invalid.file_protection_policy.targets[0].path = path.into();
        assert!(invalid.validate().is_err());
    }
    let mut invalid = original;
    invalid.file_protection_policy.targets[0].protections.read = false;
    assert!(invalid.validate().is_err());
}

#[test]
fn minimal_registration_has_no_client_generated_id_and_optional_level_is_checked() {
    for hierarchy in ["v1_memory", "v2_unified"] {
        let mut value = serde_json::json!({"kernel_boot_id":Uuid::new_v4(),
            "hierarchy":hierarchy,"cgroup_id":"9007199254740993"});
        let request: CgroupRegistrationRequest = serde_json::from_value(value.clone()).unwrap();
        request.validate().unwrap();
        assert_eq!(request.root_level, None);
        for level in [0_u32, 4096, u32::MAX] {
            value["root_level"] = level.into();
            assert!(
                serde_json::from_value::<CgroupRegistrationRequest>(value.clone())
                    .unwrap()
                    .validate()
                    .is_err()
            );
        }
        value["root_level"] = 4.into();
        serde_json::from_value::<CgroupRegistrationRequest>(value.clone())
            .unwrap()
            .validate()
            .unwrap();
        value["registration_id"] = Uuid::new_v4().to_string().into();
        assert!(serde_json::from_value::<CgroupRegistrationRequest>(value).is_err());
    }
}

#[test]
fn file_view_is_optional_but_zero_or_old_agent_identity_is_rejected() {
    let mut request = policy();
    request.validate().unwrap();
    request.file_view_generation = Some(0);
    assert!(request.validate().is_err());
    request.file_view_generation = Some(1);
    request.validate().unwrap();
    let mut value = serde_json::to_value(request).unwrap();
    value["agent_id"] = "unused".into();
    assert!(serde_json::from_value::<CgroupPolicyRequest>(value).is_err());
}

#[test]
fn default_wire_capabilities_never_claim_enforcement() {
    let capabilities: CgroupCapabilities = serde_json::from_str("{}").unwrap();
    assert!(!capabilities.kernel_enforcement);
    assert!(!capabilities.file_resolution);
    assert!(!capabilities.target_registration);
    assert!(!capabilities.pinned_restart_recovery);
    assert!(!capabilities.enforcer_restart_recovery);
    assert!(!capabilities.exact_file_delete_protection);
    assert!(!capabilities.directory_tree_delete_protection);
    assert_eq!(capabilities.cgroup, CgroupFileCapabilities::default());
    let value = serde_json::to_value(capabilities).unwrap();
    assert!(value.get("version").is_none());
    assert_eq!(
        value["cgroup"],
        serde_json::json!({
            "read":false,"write":false,"delete":false,"coverage_modes":[]
        })
    );
}

#[test]
fn nested_cgroup_capabilities_round_trip_without_pid_or_legacy_fields() {
    let value = serde_json::json!({"cgroup":{
        "read":true,"write":true,"delete":true,"coverage_modes":["file_syscalls"]
    }});
    let capabilities: CgroupCapabilities = serde_json::from_value(value.clone()).unwrap();
    assert!(capabilities.cgroup.read && capabilities.cgroup.write && capabilities.cgroup.delete);
    assert_eq!(
        capabilities.cgroup.coverage_modes,
        vec![CgroupCoverageMode::FileSyscalls]
    );
    let encoded = serde_json::to_value(&capabilities).unwrap();
    assert_eq!(encoded["cgroup"], value["cgroup"]);
    for field in [
        "version",
        "file_read_protection",
        "ordinary_write_protection",
        "file_syscall_read_protection",
        "file_syscall_write_protection",
        "pid",
    ] {
        assert!(encoded.get(field).is_none());
        let mut old = value.clone();
        old[field] = true.into();
        assert!(serde_json::from_value::<CgroupCapabilities>(old).is_err());
    }
    for invalid in [
        serde_json::json!({"read":"true"}),
        serde_json::json!({"read":true,"coverage_modes":["unknown"]}),
        serde_json::json!({"read":true,"extra":true}),
    ] {
        assert!(serde_json::from_value::<CgroupFileCapabilities>(invalid).is_err());
    }
    // 旧PID能力结构没有改成嵌套，也不能从cgroup能力推导。
    let pid = serde_json::to_value(EnforcementCapabilities::unsupported()).unwrap();
    assert!(pid.get("cgroup").is_none());
    assert_eq!(pid["file_read_protection"], false);
    assert_eq!(pid["ordinary_write_protection"], false);
}

#[test]
fn coverage_mode_requires_explicit_opt_in_and_unknown_values_are_rejected() {
    let original = policy();
    let mut value = serde_json::to_value(&original).unwrap();
    assert!(value.get("coverage_mode").is_none());
    assert_eq!(
        serde_json::from_value::<CgroupPolicyRequest>(value.clone())
            .unwrap()
            .coverage_mode,
        CgroupCoverageMode::Full
    );
    value["coverage_mode"] = "file_syscalls".into();
    let scoped: CgroupPolicyRequest = serde_json::from_value(value.clone()).unwrap();
    scoped.validate().unwrap();
    assert_eq!(scoped.coverage_mode, CgroupCoverageMode::FileSyscalls);
    assert_eq!(
        scoped.file_protection_policy,
        original.file_protection_policy
    );
    assert_eq!(
        serde_json::to_value(scoped).unwrap()["coverage_mode"],
        "file_syscalls"
    );
    value["coverage_mode"] = "ignore_mappings".into();
    assert!(serde_json::from_value::<CgroupPolicyRequest>(value).is_err());
}

#[test]
fn binding_status_preserves_scope_without_changing_legacy_full_response() {
    let mut status = CgroupBindingStatus {
        target: CgroupTarget {
            registration_id: Uuid::new_v4(),
            kernel_boot_id: Uuid::new_v4(),
            pod_uid: Uuid::new_v4(),
            container_id: "fixture".into(),
            hierarchy: CgroupHierarchy::V1Memory,
            cgroup_id: CgroupId::new(1).unwrap(),
            include_descendants: true,
            root_level: 1,
            file_view_generation: 1,
        },
        binding_id: Uuid::new_v4(),
        policy_id: "fixture".into(),
        policy_revision: "1".into(),
        coverage_mode: Default::default(),
        superseded_by_binding_id: None,
        generation: 1,
        state: CgroupBindingState::Enforced,
        policy_committed: true,
        coverage_ready: true,
        audit_ready: true,
        gaps: vec!["audit_query_bounded".into()],
    };
    assert_eq!(status.coverage_mode, CgroupCoverageMode::Full);
    assert!(
        serde_json::to_value(&status)
            .unwrap()
            .get("coverage_mode")
            .is_none()
    );
    status.coverage_mode = CgroupCoverageMode::FileSyscalls;
    let value = serde_json::to_value(&status).unwrap();
    assert_eq!(value["coverage_mode"], "file_syscalls");
    assert_eq!(
        serde_json::from_value::<CgroupBindingStatus>(value).unwrap(),
        status
    );
}

#[test]
fn audit_query_rejects_unbounded_pages() {
    for limit in [0, 65, u32::MAX] {
        assert!(
            CgroupRequest::new(CgroupOperation::GetCgroupAudit {
                after_sequence: 0,
                limit
            })
            .validate()
            .is_err()
        );
    }
}

#[test]
fn nil_query_and_zero_generation_detach_are_rejected() {
    assert!(
        CgroupRequest::new(CgroupOperation::GetBinding {
            binding_id: Uuid::nil()
        })
        .validate()
        .is_err()
    );
    assert!(
        CgroupRequest::new(CgroupOperation::DetachCgroupFilePolicy(
            CgroupDetachRequest {
                registration_id: Uuid::new_v4(),
                binding_id: Uuid::new_v4(),
                expected_generation: 0,
            }
        ))
        .validate()
        .is_err()
    );
}
