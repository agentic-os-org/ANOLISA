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
fn documented_examples_decode_as_real_wire_types() {
    let document = include_str!("../../../docs/design/acs-cgroup-seccore-interface_zh.md");
    let mut count = 0;
    let mut successful_types = std::collections::BTreeSet::new();
    for block in document.split("```json\n").skip(1) {
        let json = block.split("\n```").next().unwrap();
        let value: serde_json::Value = serde_json::from_str(json).unwrap();
        if value.get("protocol_version").is_some() {
            if value.get("result").is_some() {
                let response: Response = serde_json::from_value(value).unwrap();
                assert_eq!(response.protocol_version, PROTOCOL_VERSION);
                if let Ok(body) = response.result {
                    let ResponseBody::Cgroup(body) = body else {
                        panic!("not a cgroup response");
                    };
                    let kind = match body {
                        CgroupResponse::Capabilities(capabilities) => {
                            assert_eq!(capabilities.version, CGROUP_CONTROL_VERSION);
                            "capabilities"
                        }
                        CgroupResponse::Registered(target) => {
                            target.validate().unwrap();
                            "registered"
                        }
                        CgroupResponse::Binding(status) => {
                            assert_documented_status(&status);
                            assert_eq!(status.state, CgroupBindingState::Enforced);
                            "binding"
                        }
                        CgroupResponse::Bindings(statuses) => {
                            for status in statuses {
                                assert_documented_status(&status);
                            }
                            "bindings"
                        }
                        CgroupResponse::Detached(status) => {
                            assert_documented_status(&status);
                            assert_eq!(status.state, CgroupBindingState::Detached);
                            "detached"
                        }
                        CgroupResponse::Released { registration_id } => {
                            assert!(!registration_id.is_nil());
                            "released"
                        }
                    };
                    successful_types.insert(kind);
                }
            } else {
                let request: Request = serde_json::from_value(value).unwrap();
                let Command::Cgroup(payload) = request.command else {
                    panic!("not a cgroup request");
                };
                payload.validate().unwrap();
            }
        } else {
            let operation: CgroupOperation = serde_json::from_value(value).unwrap();
            CgroupRequest::new(operation).validate().unwrap();
        }
        count += 1;
    }
    assert_eq!(count, 11);
    assert_eq!(
        successful_types,
        std::collections::BTreeSet::from([
            "capabilities",
            "registered",
            "binding",
            "bindings",
            "detached",
            "released",
        ])
    );
}

// 目标返回样例只验证契约一致，不将 Mock 预设当作真实服务已生效。
fn assert_documented_status(status: &CgroupBindingStatus) {
    status.target.validate().unwrap();
    assert!(!status.binding_id.is_nil());
    assert!(status.generation > 0);
    match status.state {
        CgroupBindingState::Enforced => assert!(status.policy_committed && status.coverage_ready),
        CgroupBindingState::Detached => assert!(!status.policy_committed && !status.coverage_ready),
        _ => {}
    }
    if !status.audit_ready {
        assert!(status.gaps.iter().any(|gap| gap == "audit_unavailable"));
    }
}

#[test]
fn cgroup_extension_round_trips_without_changing_outer_version() {
    let commands = [
        CgroupOperation::GetCapabilities,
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
fn child_protocol_version_fails_before_execution() {
    let mut request = CgroupRequest::new(CgroupOperation::GetCapabilities);
    request.version = 1;
    assert!(matches!(
        request.validate(),
        Err(CgroupControlError::UnsupportedVersion(1))
    ));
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
    assert!(!capabilities.file_read_protection);
    assert!(!capabilities.ordinary_write_protection);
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
