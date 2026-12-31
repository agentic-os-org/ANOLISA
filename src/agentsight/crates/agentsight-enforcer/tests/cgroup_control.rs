//! 在真实 UDS 上验证新 cgroup 客户端、分发和拒绝语义，不加载 BPF。
#![cfg(feature = "mock-backend")]

// 直接编译生产客户端；本测试不调用其 PID/订阅 API，保留完整代码验证传输兼容。
#[allow(dead_code)]
#[path = "../../../src/enforcement/client.rs"]
mod client;

use std::io::BufReader;
use std::os::unix::net::UnixStream;
use std::sync::{Arc, atomic::AtomicBool};
use std::thread;
use std::time::Duration;

use agentsight_enforcement_protocol::*;
use agentsight_enforcer::{EnforcementBackend, EnforcerService, MockBackend};
use client::{EnforcementClient, EnforcementError};
use uuid::Uuid;

#[test]
fn explicitly_trusted_uid_does_not_grant_an_unconfigured_root_peer() {
    let path = std::env::temp_dir().join(format!("cgroup-uid-{}.sock", Uuid::new_v4()));
    let backend = Arc::new(MockBackend::new());
    let service = EnforcerService::bind(&path, Arc::clone(&backend), None)
        .unwrap()
        .with_trusted_uid(unsafe { libc::geteuid() }.wrapping_add(1));
    let stop = Arc::new(AtomicBool::new(false));
    let worker_stop = Arc::clone(&stop);
    let worker = thread::spawn(move || service.serve_until(&worker_stop).unwrap());
    let stream = UnixStream::connect(&path).unwrap();
    stream
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let response: Response = read_frame(&mut BufReader::new(stream)).unwrap().unwrap();
    assert_eq!(response.result.unwrap_err().code, "unauthorized");
    assert_eq!(response.request_id, Uuid::nil());
    assert!(backend.bindings().unwrap().is_empty());
    stop.store(true, std::sync::atomic::Ordering::Release);
    worker.join().unwrap();
}

#[test]
fn trusted_entry_bounds_idle_connections_and_recovers_budget() {
    let path = std::env::temp_dir().join(format!("cgroup-budget-{}.sock", Uuid::new_v4()));
    let backend = Arc::new(MockBackend::new());
    let service = EnforcerService::bind(&path, backend, None)
        .unwrap()
        .with_trusted_uid(unsafe { libc::geteuid() });
    let stop = Arc::new(AtomicBool::new(false));
    let worker_stop = Arc::clone(&stop);
    let worker = thread::spawn(move || service.serve_until(&worker_stop).unwrap());
    let idle: Vec<_> = (0..8)
        .map(|_| UnixStream::connect(&path).unwrap())
        .collect();
    let excess = UnixStream::connect(&path).unwrap();
    excess
        .set_read_timeout(Some(Duration::from_secs(2)))
        .unwrap();
    let response: Response = read_frame(&mut BufReader::new(excess)).unwrap().unwrap();
    assert_eq!(response.result.unwrap_err().code, "capacity_exceeded");
    drop(idle);
    let client = EnforcementClient::new(&path).with_timeout(Duration::from_secs(2));
    let mut recovered = false;
    for _ in 0..20 {
        if client.cgroup_capabilities().is_ok() {
            recovered = true;
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    assert!(recovered);
    stop.store(true, std::sync::atomic::Ordering::Release);
    worker.join().unwrap();
}

#[test]
fn new_commands_are_reachable_but_never_create_fake_pid_bindings() {
    let path = std::env::temp_dir().join(format!("cgroup-interface-{}.sock", Uuid::new_v4()));
    let backend = Arc::new(MockBackend::new());
    let service = EnforcerService::bind(&path, Arc::clone(&backend), None).unwrap();
    let stop = Arc::new(AtomicBool::new(false));
    let worker_stop = Arc::clone(&stop);
    let worker = thread::spawn(move || service.serve_until(&worker_stop).unwrap());
    let client = EnforcementClient::new(&path).with_timeout(Duration::from_secs(2));
    let capabilities = client.cgroup_capabilities().unwrap();
    assert_eq!(capabilities.cgroup, CgroupFileCapabilities::default());
    assert!(
        !capabilities.target_registration
            && !capabilities.file_resolution
            && !capabilities.kernel_enforcement
    );
    assert!(
        capabilities
            .gaps
            .iter()
            .any(|gap| gap == "file_resolution_unavailable")
    );

    let target = CgroupTarget {
        registration_id: Uuid::new_v4(),
        kernel_boot_id: Uuid::new_v4(),
        pod_uid: Uuid::new_v4(),
        container_id: "fixture-instance".into(),
        hierarchy: CgroupHierarchy::V1Memory,
        cgroup_id: CgroupId::new((1 << 53) + 1).unwrap(),
        include_descendants: true,
        root_level: 2,
        file_view_generation: 1,
    };
    for operation in [
        CgroupOperation::RegisterCgroupTarget((&target).into()),
        CgroupOperation::GetBinding {
            binding_id: Uuid::new_v4(),
        },
        CgroupOperation::ListBindings,
        CgroupOperation::ApplyCgroupFilePolicy(CgroupPolicyRequest {
            registration_id: target.registration_id,
            binding_id: Uuid::new_v4(),
            file_view_generation: None,
            policy_id: "fixture-policy".into(),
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
        }),
        CgroupOperation::DetachCgroupFilePolicy(CgroupDetachRequest {
            registration_id: target.registration_id,
            binding_id: Uuid::new_v4(),
            expected_generation: 1,
        }),
        CgroupOperation::ReleaseCgroupTarget {
            registration_id: target.registration_id,
        },
    ] {
        assert!(
            matches!(client.cgroup(CgroupRequest::new(operation)), Err(EnforcementError::Remote { code, .. }) if code == "unsupported_environment")
        );
    }
    let observed = CgroupRequest::new(CgroupOperation::RegisterObservedCgroupTarget(
        ObservedCgroupRegistrationRequest {
            kernel_boot_id: target.kernel_boot_id,
            hierarchy: target.hierarchy,
            cgroup_id: target.cgroup_id,
            root_level: target.root_level,
            additional_attributes: Some(CgroupAdditionalAttributes {
                kubernetes: KubernetesCgroupIdentity {
                    pod_uid: target.pod_uid,
                    container_id: format!("containerd://{}", "ab".repeat(32)),
                    container_name: None,
                },
            }),
        },
    ));
    assert!(
        matches!(client.cgroup(observed), Err(EnforcementError::Remote { code, .. }) if code == "target_identity_unavailable")
    );
    let mut request = serde_json::to_value(Request::new(Command::Cgroup(CgroupRequest::new(
        CgroupOperation::GetCapabilities,
    ))))
    .unwrap();
    request["command"]["params"]["version"] = 2.into();
    let mut stream = UnixStream::connect(&path).unwrap();
    write_frame(&mut stream, &request).unwrap();
    let response: Response = read_frame(&mut BufReader::new(stream)).unwrap().unwrap();
    assert_eq!(response.request_id, Uuid::nil());
    assert_eq!(response.result.unwrap_err().code, "invalid_frame");
    let request = Request::new(Command::Cgroup(CgroupRequest::new(
        CgroupOperation::GetBinding {
            binding_id: Uuid::nil(),
        },
    )));
    let mut stream = UnixStream::connect(&path).unwrap();
    write_frame(&mut stream, &request).unwrap();
    let response: Response = read_frame(&mut BufReader::new(stream)).unwrap().unwrap();
    assert_eq!(response.result.unwrap_err().code, "invalid_request");
    assert!(backend.bindings().unwrap().is_empty());
    assert!(client.bindings().unwrap().is_empty());
    assert_eq!(client.health().unwrap().backend, "mock");
    stop.store(true, std::sync::atomic::Ordering::Release);
    worker.join().unwrap();
    assert!(!path.exists());
}
