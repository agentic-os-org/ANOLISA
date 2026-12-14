use super::*;

#[test]
fn local_capabilities_and_submit_launch_use_the_sealed_catalog() {
    let root = private_tempdir();
    let socket_path = private_directory(&root, "runtime").join("gateway.sock");
    let database_path = root.path().join("gateway.db");
    let config = daemon_config(socket_path.clone(), database_path);
    let workspace = config.launch_catalog.default_workspace().clone();
    let mut daemon = GatewayDaemon::bind(config).unwrap();
    let shutdown = Arc::new(AtomicBool::new(false));
    let server_shutdown = Arc::clone(&shutdown);
    let server = std::thread::spawn(move || daemon.serve_until(&server_shutdown));
    let client = LocalGatewayClient::new(socket_path);

    let GatewayResult::Capabilities(capabilities) = client.capabilities(RequestId::new()).unwrap()
    else {
        panic!("capability request must return the launch catalog")
    };
    assert_eq!(capabilities.default_workspace, workspace);
    assert_eq!(capabilities.default_approval, ApprovalPolicy::AllowAll);
    assert_eq!(capabilities.runtimes[0].runtime, TaskRuntime::Core);
    assert_eq!(capabilities.runtimes[0].readiness, LaunchReadiness::Ready);
    assert_eq!(
        capabilities.runtimes[0].security,
        RuntimeSecurityPosture {
            delegated_local_authority: true,
            gateway_brokered_effects: false,
            checkpoint_is_baseline_only: false,
        }
    );
    assert!(matches!(
        capabilities.runtimes[1].readiness,
        LaunchReadiness::Unavailable { .. }
    ));

    let launch = TaskLaunchSpecV1::new(
        BoundedText::new("inspect the failed service").unwrap(),
        TaskRuntime::Core,
        workspace,
        CheckpointPolicy::Off,
        ApprovalPolicy::AllowAll,
    );
    let GatewayResult::Task(task) = client
        .submit_launch(SubmitLaunch {
            request_id: RequestId::new(),
            idempotency_key: IdempotencyKey::new("sealed-launch").unwrap(),
            launch: launch.clone(),
        })
        .unwrap()
    else {
        panic!("launch submission must return its Task")
    };
    assert_eq!(
        task.launch,
        Some(TaskLaunchDescriptorV1::from_spec(
            sha256_digest(launch.goal.as_str().as_bytes()),
            &launch,
        ))
    );
    assert_eq!(task.state, TaskState::Queued);
    assert_eq!(task.target.identifier.as_str(), "workspace-write-v1");

    shutdown.store(true, Ordering::Relaxed);
    server.join().unwrap().unwrap();
}

#[test]
fn task_list_omits_private_goals_and_stays_compact() {
    let root = private_tempdir();
    let socket_path = private_directory(&root, "runtime").join("gateway.sock");
    let database_path = root.path().join("gateway.db");
    let config = daemon_config(socket_path.clone(), database_path);
    let workspace = config.launch_catalog.default_workspace().clone();
    let mut daemon = GatewayDaemon::bind(config).unwrap();
    let shutdown = Arc::new(AtomicBool::new(false));
    let server_shutdown = Arc::clone(&shutdown);
    let server = std::thread::spawn(move || daemon.serve_until(&server_shutdown));
    let client = LocalGatewayClient::new(socket_path);
    let sentinel = "PRIVATE_GOAL_SENTINEL_";
    let private_goal = format!("{sentinel}{}", "x".repeat(MAX_TEXT_BYTES - sentinel.len()));

    for index in 0..20 {
        let launch = TaskLaunchSpecV1::new(
            BoundedText::new(private_goal.clone()).unwrap(),
            TaskRuntime::Core,
            workspace.clone(),
            CheckpointPolicy::Off,
            ApprovalPolicy::AllowAll,
        );
        let GatewayResult::Task(task) = client
            .submit_launch(SubmitLaunch {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new(format!("compact-list-{index}")).unwrap(),
                launch,
            })
            .unwrap()
        else {
            panic!("launch submission must return its Task")
        };
        assert!(task.launch.is_some());
    }

    let GatewayResult::Tasks(page) = client.list(RequestId::new(), 20).unwrap() else {
        panic!("list must return Task projections")
    };
    let json = serde_json::to_vec(&page).unwrap();
    assert_eq!(page.tasks.len(), 20);
    assert!(!json
        .windows(sentinel.len())
        .any(|window| window == sentinel.as_bytes()));
    assert!(
        json.len() < 64 * 1024,
        "safe list projection is unexpectedly large"
    );
    assert!(page.tasks.iter().all(|task| task
        .launch
        .as_ref()
        .is_some_and(|launch| launch.goal_digest == sha256_digest(private_goal.as_bytes()))));

    shutdown.store(true, Ordering::Relaxed);
    server.join().unwrap().unwrap();
}

#[test]
fn local_client_controls_durable_task_through_authenticated_socket() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let database_path = root.path().join("gateway.db");
    let mut daemon =
        GatewayDaemon::bind(daemon_config(socket_path.clone(), database_path)).unwrap();
    let shutdown = Arc::new(AtomicBool::new(false));
    let server_shutdown = Arc::clone(&shutdown);
    let server = std::thread::spawn(move || daemon.serve_until(&server_shutdown));

    let client = LocalGatewayClient::new(socket_path.clone());
    assert_eq!(client.ping(RequestId::new()).unwrap(), GatewayResult::Pong);
    let request = submit("submit-once");
    let first = client.submit(request.clone()).unwrap();
    let GatewayResult::Task(task) = first else {
        panic!("submit must return a Task")
    };
    assert_eq!(task.state, TaskState::Queued);
    let GatewayResult::Task(replay) = client.submit(request).unwrap() else {
        panic!("replay must return a Task")
    };
    assert_eq!(replay.task_id, task.task_id);

    let GatewayResult::Tasks(tasks) = client.list(RequestId::new(), 64).unwrap() else {
        panic!("list must return authorized Tasks")
    };
    assert_eq!(tasks.tasks, vec![task.clone()]);

    let GatewayResult::Events(page) = client
        .events(RequestId::new(), task.task_id.clone(), None, 1)
        .unwrap()
    else {
        panic!("events must return a page")
    };
    assert_eq!(page.events.len(), 1);
    assert!(page.has_more);

    let run_id = task.active_run_id.clone().unwrap();
    let GatewayResult::Cancelled(cancelled) = client
        .cancel(CancelTask {
            request_id: RequestId::new(),
            idempotency_key: IdempotencyKey::new("cancel-once").unwrap(),
            task_id: task.task_id.clone(),
            run_id: run_id.clone(),
            expected_revision: Some(task.revision),
        })
        .unwrap()
    else {
        panic!("cancel must return a projection")
    };
    assert_eq!(cancelled.state, TaskState::Cancelled);
    let GatewayResult::Cancelled(replayed) = client
        .cancel(CancelTask {
            request_id: RequestId::new(),
            idempotency_key: IdempotencyKey::new("cancel-once").unwrap(),
            task_id: task.task_id,
            run_id,
            expected_revision: Some(task.revision),
        })
        .unwrap()
    else {
        panic!("cancel replay must return a projection")
    };
    assert_eq!(replayed, cancelled);

    shutdown.store(true, Ordering::Relaxed);
    server.join().unwrap().unwrap();
    assert!(!socket_path.exists());
}

#[test]
fn local_api_replays_submit_after_response_loss_and_rejects_digest_change() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let database_path = root.path().join("gateway.db");
    let mut daemon =
        GatewayDaemon::bind(daemon_config(socket_path.clone(), database_path)).unwrap();
    let shutdown = Arc::new(AtomicBool::new(false));
    let server_shutdown = Arc::clone(&shutdown);
    let server = std::thread::spawn(move || daemon.serve_until(&server_shutdown));

    let mut request = submit("lost-submit-response");
    let mut abandoned = UnixStream::connect(&socket_path).unwrap();
    write_frame(
        &mut abandoned,
        &GatewayRequest::Submit {
            api_version: GATEWAY_API_VERSION.to_owned(),
            request: request.clone(),
        },
    )
    .unwrap();
    drop(abandoned);

    request.request_id = RequestId::new();
    let client = LocalGatewayClient::new(socket_path.clone());
    let GatewayResult::Task(replayed) = client.submit(request.clone()).unwrap() else {
        panic!("retry after response loss must return the durable Task")
    };
    assert_eq!(replayed.state, TaskState::Queued);

    request.request_id = RequestId::new();
    request.intent = BoundedText::new("different command digest").unwrap();
    assert!(matches!(
        client.submit(request),
        Err(GatewayDaemonError::Remote {
            code,
            recoverable: false,
            ..
        }) if code == "idempotency_conflict"
    ));

    let GatewayResult::Events(events) = client
        .events(RequestId::new(), replayed.task_id, None, 16)
        .unwrap()
    else {
        panic!("replayed Task must retain its original event stream")
    };
    assert_eq!(events.events.len(), 2);
    assert!(!events.has_more);

    shutdown.store(true, Ordering::Relaxed);
    server.join().unwrap().unwrap();
    assert!(!socket_path.exists());
}

#[test]
fn local_api_queues_only_an_explicit_retry_and_replays_it() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let database_path = root.path().join("gateway.db");
    let mut daemon =
        GatewayDaemon::bind(daemon_config(socket_path.clone(), database_path.clone())).unwrap();
    let installation = daemon.installation_id().clone();
    let actor = actor_id_for_uid(&installation, Uid::effective().as_raw()).unwrap();
    let queued = daemon
        .coordinator
        .submit(&actor, submit("local-explicit-retry"))
        .unwrap();
    let previous_run_id = queued.active_run_id.clone().unwrap();
    let retryable = ContractError::new(
        "runtime_busy",
        ErrorCategory::RuntimeUnavailable,
        true,
        "Runtime is temporarily unavailable",
    )
    .unwrap();
    let (factory, _) = fake_factory([RuntimePoll::Failed(retryable)]);
    let mut scheduler = TaskScheduler::open(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-local-retry").unwrap(),
        factory,
    )
    .unwrap();
    let failed_at = now_ms().unwrap().saturating_add(1);
    scheduler.tick(failed_at).unwrap();
    scheduler.tick(failed_at + 1).unwrap();
    assert_eq!(scheduler.tick(failed_at + 2).unwrap(), SchedulerTick::Idle);
    let suspended = daemon.coordinator.get(&actor, &queued.task_id).unwrap();
    assert_eq!(suspended.state, TaskState::Suspended);
    drop(scheduler);

    let shutdown = Arc::new(AtomicBool::new(false));
    let server_shutdown = Arc::clone(&shutdown);
    let server = std::thread::spawn(move || daemon.serve_until(&server_shutdown));
    let client = LocalGatewayClient::new(socket_path.clone());
    let mut request = RetryTask {
        request_id: RequestId::new(),
        idempotency_key: IdempotencyKey::new("local-retry-once").unwrap(),
        task_id: queued.task_id.clone(),
        previous_run_id: previous_run_id.clone(),
        expected_revision: Some(suspended.revision),
    };
    let GatewayResult::Retried(retried) = client.retry(request.clone()).unwrap() else {
        panic!("explicit retry must return the queued replacement Run")
    };
    assert_eq!(retried.state, TaskState::Queued);
    assert_ne!(retried.active_run_id.as_ref(), Some(&previous_run_id));

    request.request_id = RequestId::new();
    let GatewayResult::Retried(replayed) = client.retry(request.clone()).unwrap() else {
        panic!("same retry key and digest must replay")
    };
    assert_eq!(replayed, retried);

    request.request_id = RequestId::new();
    request.previous_run_id = retried.active_run_id.unwrap();
    assert!(matches!(
        client.retry(request),
        Err(GatewayDaemonError::Remote {
            code,
            recoverable: false,
            ..
        }) if code == "idempotency_conflict"
    ));

    shutdown.store(true, Ordering::Relaxed);
    server.join().unwrap().unwrap();
    assert!(!socket_path.exists());
}

#[test]
fn slow_same_uid_connections_cannot_starve_scheduler_or_following_client() {
    let root = private_tempdir();
    let socket_dir = private_directory(&root, "runtime");
    let socket_path = socket_dir.join("gateway.sock");
    let database_path = root.path().join("gateway.db");
    let mut daemon =
        GatewayDaemon::bind(daemon_config(socket_path.clone(), database_path.clone())).unwrap();
    let installation = daemon.installation_id().clone();
    let actor = actor_id_for_uid(&installation, Uid::effective().as_raw()).unwrap();
    let queued = daemon
        .coordinator
        .submit(&actor, submit("slow-client-starvation"))
        .unwrap();
    let (factory, _) = fake_factory([RuntimePoll::Pending, RuntimePoll::Succeeded]);
    daemon.scheduler = Some(
        TaskScheduler::open(
            &database_path,
            Some(installation),
            BoundedOpaque::new("worker-slow-client").unwrap(),
            Box::new(factory) as Box<dyn RuntimeFactory>,
        )
        .unwrap(),
    );

    // Queue both hostile clients before the serve loop starts so the valid
    // request cannot bypass either serial admission quantum.
    let idle = UnixStream::connect(&socket_path).unwrap();
    let mut partial = UnixStream::connect(&socket_path).unwrap();
    partial.write_all(&64_u32.to_be_bytes()).unwrap();
    partial.write_all(b"{").unwrap();

    let shutdown = Arc::new(AtomicBool::new(false));
    let server_shutdown = Arc::clone(&shutdown);
    let server = std::thread::spawn(move || daemon.serve_until(&server_shutdown));
    let started = Instant::now();
    let result = LocalGatewayClient::new(socket_path.clone())
        .get(RequestId::new(), queued.task_id)
        .unwrap();

    let GatewayResult::Task(task) = result else {
        panic!("valid request after slow clients must return a Task")
    };
    assert_eq!(task.state, TaskState::Succeeded);
    assert!(started.elapsed() < Duration::from_secs(4));

    drop(idle);
    drop(partial);
    shutdown.store(true, Ordering::Relaxed);
    server.join().unwrap().unwrap();
    assert!(!socket_path.exists());
}

#[test]
fn drip_fed_frames_cannot_extend_connection_admission() {
    for drip_header in [true, false] {
        let root = private_tempdir();
        let socket_dir = private_directory(&root, "runtime");
        let mut daemon = GatewayDaemon::bind(daemon_config(
            socket_dir.join("gateway.sock"),
            root.path().join("gateway.db"),
        ))
        .unwrap();
        let (stream, mut peer) = UnixStream::pair().unwrap();
        peer.set_write_timeout(Some(CONNECTION_ADMISSION_QUANTUM))
            .unwrap();
        let mut wire = 128_u32.to_be_bytes().to_vec();
        wire.extend_from_slice(&[b' '; 20]);
        let offset = if drip_header {
            0
        } else {
            peer.write_all(&wire[..4]).unwrap();
            4
        };
        let writer = std::thread::spawn(move || {
            // Each gap is well below the socket timeout, but the complete
            // frame outlives the serial handler's admission quantum.
            for byte in &wire[offset..] {
                std::thread::sleep(Duration::from_millis(50));
                if peer.write_all(&[*byte]).is_err() {
                    break;
                }
            }
        });

        let started = Instant::now();
        let result = daemon.handle_connection(stream);
        let elapsed = started.elapsed();
        writer.join().unwrap();

        assert!(
            matches!(
                result,
                Err(GatewayDaemonError::Io(ref error))
                    if matches!(error.kind(), ErrorKind::WouldBlock | ErrorKind::TimedOut)
            ),
            "drip_header={drip_header}: {result:?}"
        );
        assert!(
            elapsed < Duration::from_millis(750),
            "drip_header={drip_header}: admission took {elapsed:?}"
        );
    }
}
