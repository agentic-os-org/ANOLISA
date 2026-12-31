//! 在独立内核表上验证存活进程重绑不影响其他树的策略。

use super::*;

#[test]
#[ignore = "requires root, active BPF LSM, private pins, unlimited memlock, and --test-threads=1"]
fn detached_live_tree_can_rebind_while_peer_remains_protected() {
    let files = Files::new("pid-tree-file-guard");
    let first = files.source();
    let second = TreeFiles::text(&files.root.join("second")).to_owned();
    fs::write(&second, b"independent fixture").expect("second fixture");
    let mut a = Worker::spawn(&first);
    let mut b = Worker::spawn(&second);
    let backend = ActPlaneBackend::open().expect("real kernel backend");

    let request_a = read_policy(&a, &first);
    let binding_a = backend.apply(request_a.clone()).expect("bind A");
    assert_eq!(
        backend.apply(request_a.clone()).expect("retry A"),
        binding_a
    );
    let other = files.root.join("other");
    fs::write(&other, b"third fixture").expect("third fixture");
    let duplicate_tree = read_policy(&a, TreeFiles::text(&other));
    let duplicate_id = duplicate_tree.binding_id;
    assert!(
        matches!(backend.apply(duplicate_tree), Err(BackendError::BindingConflict(id)) if id == duplicate_id)
    );
    assert!(matches!(
        backend.apply(read_policy(&b, &first)),
        Err(BackendError::BindingConflict(_))
    ));
    let binding_b = backend
        .apply(read_policy(&b, &second))
        .expect("bind independent B");
    for worker in [&mut a, &mut b] {
        assert_eq!(worker.run("read"), "errno=1");
        assert_eq!(worker.run("readchild"), "errno=1");
    }

    let old_id = binding_a.request.binding_id;
    backend.detach(old_id).expect("detach only A");
    assert!(
        matches!(backend.apply(request_a), Err(BackendError::BindingConflict(id)) if id == old_id)
    );
    assert_eq!(a.run("read"), "ok");
    assert_eq!(b.run("readchild"), "errno=1");

    let mut new_policy = read_policy(&a, &first);
    new_policy.policy_revision = "2".into();
    new_policy.file_protection_policy.as_mut().unwrap().targets[0].protections = FileProtections {
        delete: true,
        ordinary_write: true,
        read: false,
    };
    let new_binding = backend.apply(new_policy).expect("rebind same live root A");
    assert_eq!(new_binding.request.root_pid, binding_a.request.root_pid);
    assert_eq!(
        new_binding.request.process_start_time,
        binding_a.request.process_start_time
    );
    assert_ne!(new_binding.domain_id, binding_a.domain_id);
    assert_eq!(a.run("read"), "ok");
    assert_eq!(a.run("writeonly"), "errno=1");
    assert_eq!(a.run("unlink"), "errno=1");
    assert_eq!(a.run("rename"), "errno=1");
    assert_eq!(b.run("readchild"), "errno=1");
    assert!(
        matches!(backend.detach(old_id), Err(BackendError::MissingBinding(id)) if id == old_id)
    );
    assert_eq!(a.run("writeonly"), "errno=1");
    assert_eq!(b.run("read"), "errno=1");

    backend
        .detach(new_binding.request.binding_id)
        .expect("detach new A");
    assert_eq!(a.run("writeonly"), "ok");
    assert_eq!(b.run("read"), "errno=1");
    backend
        .detach(binding_b.request.binding_id)
        .expect("detach B");
    assert_eq!(b.run("read"), "ok");
    backend.shutdown().expect("shutdown");
}

#[test]
#[ignore = "requires root, BPF LSM, private pins and --test-threads=1"]
fn leased_socket_applies_and_rebinds_independent_pid_trees() {
    use agentsight_enforcement_protocol::{
        Binding, Command, HealthStatus, ReplaceOutcome, ReplacePolicy, Request, Response,
        ResponseBody, ViolationEvent, read_frame, write_frame,
    };
    use agentsight_enforcer::EnforcerService;
    use std::os::unix::net::UnixStream;
    use std::sync::{
        Arc,
        atomic::{AtomicBool, Ordering},
    };

    struct DropLeaseAfterApply {
        kernel: ActPlaneBackend,
        lease_to_close: std::sync::Mutex<Option<UnixStream>>,
    }
    impl EnforcementBackend for DropLeaseAfterApply {
        fn health(&self) -> Result<HealthStatus, BackendError> {
            self.kernel.health()
        }
        fn apply(&self, request: ApplyPolicy) -> Result<Binding, BackendError> {
            let binding = self.kernel.apply(request)?;
            if let Some(lease) = self.lease_to_close.lock().unwrap().take() {
                assert_eq!(binding.state, BindingState::Enforced);
                // 在实际内核下发完成后关闭租约，保证触发的是回滚而不是准入拒绝。
                lease
                    .shutdown(std::net::Shutdown::Both)
                    .expect("close required stream after apply");
            }
            Ok(binding)
        }
        fn apply_credential_policy(
            &self,
            request: ApplyCredentialPolicy,
        ) -> Result<Binding, BackendError> {
            self.kernel.apply_credential_policy(request)
        }
        fn replace(&self, request: ReplacePolicy) -> Result<ReplaceOutcome, BackendError> {
            self.kernel.replace(request)
        }
        fn detach(&self, id: Uuid) -> Result<(), BackendError> {
            self.kernel.detach(id)
        }
        fn bindings(&self) -> Result<Vec<Binding>, BackendError> {
            self.kernel.bindings()
        }
        fn subscribe(&self, id: Uuid, class: SubscriberClass) -> Receiver<ViolationEvent> {
            self.kernel.subscribe(id, class)
        }
        fn unsubscribe(&self, id: Uuid) {
            self.kernel.unsubscribe(id);
        }
        fn record_required_delivery_loss(&self, count: u64) {
            self.kernel.record_required_delivery_loss(count);
        }
        fn subscribe_security_events(&self) -> Receiver<SecurityEvent> {
            self.kernel.subscribe_security_events()
        }
        fn record_security_delivery_loss(&self, count: u64) {
            self.kernel.record_security_delivery_loss(count);
        }
    }

    struct Stop(Arc<AtomicBool>, Option<std::thread::JoinHandle<()>>);
    impl Drop for Stop {
        fn drop(&mut self) {
            self.0.store(true, Ordering::Release);
            if let Some(handle) = self.1.take() {
                let _ = handle.join();
            }
        }
    }
    fn rpc(stream: &mut UnixStream, command: Command) -> Response {
        stream
            .set_read_timeout(Some(Duration::from_secs(8)))
            .unwrap();
        let request = Request::new(command);
        write_frame(stream, &request).unwrap();
        let response: Response = read_frame(&mut BufReader::new(stream)).unwrap().unwrap();
        assert_eq!(request.request_id, response.request_id);
        response
    }

    let files = Files::new("pid-tree-file-guard");
    let first = files.source();
    let second = TreeFiles::text(&files.root.join("peer")).to_owned();
    fs::write(&second, b"peer fixture").unwrap();
    let mut a = Worker::spawn(&first);
    let mut b = Worker::spawn(&second);
    let path = files.root.join("enforcer.sock");
    let backend = Arc::new(DropLeaseAfterApply {
        kernel: ActPlaneBackend::open().unwrap(),
        lease_to_close: std::sync::Mutex::new(None),
    });
    let service = EnforcerService::bind(&path, Arc::clone(&backend), None).unwrap();
    let stop = Arc::new(AtomicBool::new(false));
    let thread_stop = Arc::clone(&stop);
    let _stop = Stop(
        stop,
        Some(std::thread::spawn(move || {
            service
                .serve_until(&thread_stop)
                .expect("serve private socket");
        })),
    );
    let call = |command| rpc(&mut UnixStream::connect(&path).unwrap(), command).result;
    let lease_id = Uuid::new_v4();
    let mut lease = UnixStream::connect(&path).unwrap();
    assert!(matches!(
        rpc(
            &mut lease,
            Command::SubscribeRequiredViolations {
                subscription_id: lease_id
            }
        )
        .result,
        Ok(ResponseBody::Subscribed)
    ));
    let apply = |request| {
        call(Command::ApplyPolicyLeased {
            request,
            required_subscription_id: lease_id,
        })
    };
    let request_a = read_policy(&a, &first);
    let old_id = request_a.binding_id;
    assert!(matches!(apply(request_a), Ok(ResponseBody::Applied(_))));
    assert!(matches!(
        apply(read_policy(&b, &second)),
        Ok(ResponseBody::Applied(_))
    ));
    assert_eq!(a.run("read"), "errno=1");
    assert_eq!(b.run("read"), "errno=1");
    assert!(matches!(
        call(Command::DetachAgent { binding_id: old_id }),
        Ok(ResponseBody::Detached)
    ));
    assert_eq!(a.run("read"), "ok");
    assert_eq!(b.run("read"), "errno=1");

    *backend.lease_to_close.lock().unwrap() = Some(lease.try_clone().unwrap());
    let abandoned = read_policy(&a, &first);
    let abandoned_id = abandoned.binding_id;
    let error =
        apply(abandoned).expect_err("disconnect after successful kernel apply must roll back");
    assert!(
        error.message.contains("disconnected during policy apply"),
        "{error:?}"
    );
    assert!(!error.message.contains("rollback failed"), "{error:?}");
    assert!(
        backend
            .bindings()
            .unwrap()
            .iter()
            .all(|binding| binding.request.binding_id != abandoned_id)
    );
    assert_eq!(a.run("read"), "ok");
    assert_eq!(b.run("readchild"), "errno=1");

    let new_lease_id = Uuid::new_v4();
    let mut new_lease = UnixStream::connect(&path).unwrap();
    assert!(matches!(
        rpc(
            &mut new_lease,
            Command::SubscribeRequiredViolations {
                subscription_id: new_lease_id
            }
        )
        .result,
        Ok(ResponseBody::Subscribed)
    ));
    assert!(matches!(
        call(Command::ApplyPolicyLeased {
            request: read_policy(&a, &first),
            required_subscription_id: new_lease_id
        }),
        Ok(ResponseBody::Applied(_))
    ));
    assert_eq!(a.run("read"), "errno=1");
    assert_eq!(b.run("read"), "errno=1");
}

#[test]
#[ignore = "requires a validation object with two inode slots and private BPF pins"]
fn failed_pid_tree_install_and_cleanup_do_not_change_the_peer() {
    let files = Files::new("pid-tree-file-guard");
    let first = files.source();
    let peer = TreeFiles::text(&files.root.join("peer")).to_owned();
    let extra = TreeFiles::text(&files.root.join("extra")).to_owned();
    fs::write(&peer, b"peer fixture").unwrap();
    fs::write(&extra, b"extra fixture").unwrap();
    let mut a = Worker::spawn(&first);
    let mut b = Worker::spawn(&peer);
    let kernel = ActPlaneBackend::open().expect("private kernel backend");
    let binding_b = kernel.apply(read_policy(&b, &peer)).expect("bind B");

    let mut request = read_policy(&a, &first);
    let policy = request.file_protection_policy.as_mut().unwrap();
    let mut target = policy.targets[0].clone();
    target.path = extra;
    policy.targets.push(target);
    let failed_id = request.binding_id;
    let error = kernel
        .apply(request)
        .expect_err("one free inode slot cannot stage two guards");
    assert!(
        error.to_string().contains("stage PID tree inode"),
        "{error}"
    );
    assert!(
        kernel
            .bindings()
            .unwrap()
            .iter()
            .all(|binding| binding.request.binding_id != failed_id)
    );
    assert_eq!(a.run("read"), "ok");
    assert_eq!(b.run("read"), "errno=1");

    let binding_a = kernel
        .apply(read_policy(&a, &first))
        .expect("partial install must return its slot");
    assert_eq!(a.run("read"), "errno=1");
    let maps = files.pin_root.join("maps");
    let inode_guard = maps.join("te_inode_guard");
    let hidden = maps.join("test_inode_guard_hidden");
    fs::rename(&inode_guard, &hidden).expect("hide only the fixture map pin");
    let failed_detach = kernel.detach(binding_a.request.binding_id);
    fs::rename(&hidden, &inode_guard).expect("restore fixture map pin");
    assert!(
        failed_detach
            .unwrap_err()
            .to_string()
            .contains("remove PID tree inode")
    );
    assert_eq!(a.run("read"), "ok");
    assert_eq!(b.run("readchild"), "errno=1");
    kernel
        .detach(binding_a.request.binding_id)
        .expect("retry scoped cleanup");
    let reapplied = kernel
        .apply(read_policy(&a, &first))
        .expect("reuse cleaned inode slot");
    assert_eq!(a.run("read"), "errno=1");
    assert_eq!(b.run("read"), "errno=1");
    kernel.detach(reapplied.request.binding_id).unwrap();
    kernel.detach(binding_b.request.binding_id).unwrap();
}

#[test]
#[ignore = "requires root, BPF LSM, private pins and --test-threads=1"]
fn pid_tree_profile_upgrade_and_rollback_use_distinct_pin_abi() {
    let files = Files::new("agent-file-guard");
    let path = files.source();
    let mut worker = Worker::spawn(&path);
    let maps = files.pin_root.join("maps");
    let pid_selector = maps.join("te_pid_tree_active");
    let old = ActPlaneBackend::open().expect("load the legacy profile");
    assert!(!pid_selector.exists());
    old.apply(read_policy(&worker, &path))
        .expect("bind legacy tree");
    assert_eq!(worker.run("read"), "errno=1");
    old.shutdown().expect("detach legacy binding");
    drop(old);
    assert_eq!(worker.run("read"), "ok");

    // SAFETY: this live test runs serially in its own process with a private pin root.
    unsafe { std::env::set_var("ACTPLANE_PINNED_PROFILE", "pid-tree-file-guard") };
    let upgraded =
        ActPlaneBackend::open().expect("load PID tree profile into the same private root");
    assert!(pid_selector.exists());
    upgraded
        .apply(read_policy(&worker, &path))
        .expect("bind the upgraded profile");
    assert_eq!(worker.run("readchild"), "errno=1");
    upgraded.shutdown().expect("detach upgraded binding");
    drop(upgraded);
    assert_eq!(worker.run("read"), "ok");

    // SAFETY: the upgraded backend has been dropped, including its polling thread.
    unsafe { std::env::set_var("ACTPLANE_PINNED_PROFILE", "agent-file-guard") };
    let rolled_back = ActPlaneBackend::open().expect("restore the legacy profile");
    assert!(!pid_selector.exists());
    rolled_back
        .apply(read_policy(&worker, &path))
        .expect("restore legacy binding");
    assert_eq!(worker.run("read"), "errno=1");
    rolled_back
        .shutdown()
        .expect("clean up the rollback fixture");
}
