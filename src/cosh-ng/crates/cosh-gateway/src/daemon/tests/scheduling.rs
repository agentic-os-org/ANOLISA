use super::*;

#[test]
fn scheduler_claims_once_records_progress_and_settles() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_id_for_uid(&installation, 1000).unwrap();
    let task = coordinator
        .submit(&actor, submit("scheduled-success"))
        .unwrap();
    let (factory, _) = fake_factory([
        RuntimePoll::Update {
            sequence: 2,
            update: RuntimeUpdate::Progress {
                summary: BoundedText::new("working").unwrap(),
            },
        },
        RuntimePoll::Succeeded,
    ]);
    let mut scheduler = TaskScheduler::open(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-a").unwrap(),
        factory,
    )
    .unwrap();
    let started_at = now_ms().unwrap().saturating_add(1);

    assert!(matches!(
        scheduler.tick(started_at).unwrap(),
        SchedulerTick::Started(TaskView {
            state: TaskState::Running,
            ..
        })
    ));
    assert!(matches!(
        scheduler.tick(started_at + 1).unwrap(),
        SchedulerTick::Progressed(_)
    ));
    assert!(matches!(
        scheduler.tick(started_at + 2).unwrap(),
        SchedulerTick::Settled(TaskView {
            state: TaskState::Succeeded,
            ..
        })
    ));
    assert_eq!(
        coordinator.get(&actor, &task.task_id).unwrap().state,
        TaskState::Succeeded
    );
}

#[test]
fn retryable_failure_requires_explicit_retry_and_replays_the_new_start_intent() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_ref_for_uid(&installation, 1000).unwrap();
    let queued = coordinator
        .submit(&actor.actor_id, submit("retryable-run"))
        .unwrap();
    let previous_run_id = queued.active_run_id.clone().unwrap();
    let submitted_candidate = coordinator
        .store
        .peek_ready_outbox(
            &scheduler::runtime_start_delivery_kind(),
            now_ms().unwrap().saturating_add(1),
        )
        .unwrap()
        .unwrap();
    let decode_catalog =
        daemon_config(root.path().join("decode.sock"), database_path.clone()).launch_catalog;
    let original_identity =
        scheduler::decode_runtime_start_intent(submitted_candidate.payload, &decode_catalog)
            .unwrap()
            .capability_profile;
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
        Some(installation.clone()),
        BoundedOpaque::new("worker-retryable-first").unwrap(),
        factory,
    )
    .unwrap();
    let started_at = now_ms().unwrap().saturating_add(1);
    assert!(matches!(
        scheduler.tick(started_at).unwrap(),
        SchedulerTick::Started(_)
    ));
    assert!(matches!(
        scheduler.tick(started_at + 1).unwrap(),
        SchedulerTick::Settled(TaskView {
            state: TaskState::Suspended,
            ..
        })
    ));
    let suspended = coordinator.get(&actor.actor_id, &queued.task_id).unwrap();
    assert_eq!(suspended.state, TaskState::Suspended);
    assert_eq!(scheduler.tick(started_at + 2).unwrap(), SchedulerTick::Idle);

    let config = daemon_config(root.path().join("unused.sock"), database_path.clone());
    let retry = RetryTask {
        request_id: RequestId::new(),
        idempotency_key: IdempotencyKey::new("explicit-retry").unwrap(),
        task_id: queued.task_id.clone(),
        previous_run_id: previous_run_id.clone(),
        expected_revision: Some(suspended.revision),
    };
    let retried = coordinator
        .retry_admitted(
            &actor,
            &GatewayCapabilityProfile::task_only_v1().governed_target(),
            config.launch_catalog.default_workspace(),
            &brokered_core_runtime(),
            retry.clone(),
        )
        .unwrap();
    assert_eq!(retried.state, TaskState::Queued);
    let next_run_id = retried.active_run_id.clone().unwrap();
    assert_ne!(next_run_id, previous_run_id);
    let retry_candidate = coordinator
        .store
        .peek_ready_outbox(
            &scheduler::runtime_start_delivery_kind(),
            now_ms().unwrap().saturating_add(1),
        )
        .unwrap()
        .unwrap();
    let retry_intent =
        scheduler::decode_runtime_start_intent(retry_candidate.payload, &decode_catalog).unwrap();
    assert_eq!(retry_intent.run_id, next_run_id);
    assert_eq!(retry_intent.capability_profile, original_identity);
    assert_eq!(
        coordinator
            .retry_admitted(
                &actor,
                &GatewayCapabilityProfile::task_only_v1().governed_target(),
                config.launch_catalog.default_workspace(),
                &brokered_core_runtime(),
                retry.clone(),
            )
            .unwrap(),
        retried
    );

    let mut conflicting = retry;
    conflicting.previous_run_id = next_run_id.clone();
    assert!(matches!(
        coordinator.retry_admitted(
            &actor,
            &GatewayCapabilityProfile::task_only_v1().governed_target(),
            config.launch_catalog.default_workspace(),
            &brokered_core_runtime(),
            conflicting,
        ),
        Err(GatewayDaemonError::Store(StoreError::IdempotencyConflict))
    ));

    let started = Arc::new(Mutex::new(Vec::new()));
    let factory = FakeFactory {
        polls: Some(VecDeque::from([RuntimePoll::Succeeded])),
        started: Arc::clone(&started),
        cancellations: Arc::new(AtomicUsize::new(0)),
        ack_sabotage_path: None,
    };
    let mut retry_scheduler = TaskScheduler::open(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-retryable-second").unwrap(),
        factory,
    )
    .unwrap();
    let retry_started_at = now_ms().unwrap().saturating_add(1);
    assert!(matches!(
        retry_scheduler.tick(retry_started_at).unwrap(),
        SchedulerTick::Started(_)
    ));
    assert_eq!(started.lock().unwrap()[0].run_id, next_run_id);
    assert!(matches!(
        retry_scheduler.tick(retry_started_at + 1).unwrap(),
        SchedulerTick::Settled(TaskView {
            state: TaskState::Succeeded,
            ..
        })
    ));
}

#[test]
fn retry_waits_for_crash_window_lease_recovery_before_queueing() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_ref_for_uid(&installation, 1000).unwrap();
    let queued = coordinator
        .submit(&actor.actor_id, submit("retry-after-release-crash"))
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
    let config = TaskSchedulerConfig {
        lease_duration: Duration::from_millis(200),
        lease_renewal_margin: Duration::from_millis(50),
        runtime_operation_timeout: Duration::from_millis(50),
    };
    let mut scheduler = TaskScheduler::open_with_config(
        &database_path,
        Some(installation.clone()),
        BoundedOpaque::new("worker-release-crash").unwrap(),
        factory,
        config,
    )
    .unwrap();
    scheduler.fail_next_terminal_lease_release_for_test();
    scheduler.tick(now_ms().unwrap()).unwrap();
    assert!(matches!(
        scheduler.tick(now_ms().unwrap()),
        Err(GatewayDaemonError::Protocol(ref message))
            if message == "injected failure before terminal Run lease release"
    ));
    let suspended = coordinator.get(&actor.actor_id, &queued.task_id).unwrap();
    assert_eq!(suspended.state, TaskState::Suspended);
    let stale_lease = coordinator.store.load_run_lease(&previous_run_id).unwrap();
    assert!(stale_lease.expires_at_ms > now_ms().unwrap());

    let admission = daemon_config(root.path().join("unused.sock"), database_path.clone());
    let retry = RetryTask {
        request_id: RequestId::new(),
        idempotency_key: IdempotencyKey::new("explicit-retry-after-release-crash").unwrap(),
        task_id: queued.task_id.clone(),
        previous_run_id: previous_run_id.clone(),
        expected_revision: Some(suspended.revision),
    };
    let blocked = coordinator.retry_admitted(
        &actor,
        &GatewayCapabilityProfile::task_only_v1().governed_target(),
        admission.launch_catalog.default_workspace(),
        &brokered_core_runtime(),
        retry.clone(),
    );
    assert!(
        matches!(
            blocked,
            Err(GatewayDaemonError::Store(StoreError::LedgerConflict { .. }))
        ),
        "unexpected retry result: {blocked:?}"
    );
    assert_eq!(
        coordinator.get(&actor.actor_id, &queued.task_id).unwrap(),
        suspended
    );

    drop(scheduler);
    while now_ms().unwrap() <= stale_lease.expires_at_ms {
        std::thread::sleep(Duration::from_millis(5));
    }
    let (factory, _) = fake_factory([]);
    let mut recovery = TaskScheduler::open_with_config(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-release-recovery").unwrap(),
        factory,
        config,
    )
    .unwrap();
    assert!(matches!(
        recovery.tick(now_ms().unwrap()).unwrap(),
        SchedulerTick::Settled(TaskView {
            state: TaskState::Suspended,
            ..
        })
    ));
    assert!(
        coordinator
            .store
            .load_run_lease(&previous_run_id)
            .unwrap()
            .generation
            > stale_lease.generation
    );
    drop(recovery);

    let retried = coordinator
        .retry_admitted(
            &actor,
            &GatewayCapabilityProfile::task_only_v1().governed_target(),
            admission.launch_catalog.default_workspace(),
            &brokered_core_runtime(),
            retry,
        )
        .unwrap();
    assert_eq!(retried.state, TaskState::Queued);
    assert_ne!(retried.active_run_id.as_ref(), Some(&previous_run_id));
}

#[test]
fn terminal_tasks_are_never_reopened_by_retry() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_ref_for_uid(&installation, 1000).unwrap();
    let queued = coordinator
        .submit(&actor.actor_id, submit("terminal-run"))
        .unwrap();
    let previous_run_id = queued.active_run_id.clone().unwrap();
    let terminal = ContractError::new(
        "invalid_runtime_request",
        ErrorCategory::InvalidRequest,
        false,
        "Runtime request is invalid",
    )
    .unwrap();
    let (factory, _) = fake_factory([RuntimePoll::Failed(terminal)]);
    let mut scheduler = TaskScheduler::open(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-terminal").unwrap(),
        factory,
    )
    .unwrap();
    let started_at = now_ms().unwrap().saturating_add(1);
    scheduler.tick(started_at).unwrap();
    assert!(matches!(
        scheduler.tick(started_at + 1).unwrap(),
        SchedulerTick::Settled(TaskView {
            state: TaskState::Failed,
            ..
        })
    ));

    let config = daemon_config(root.path().join("unused.sock"), database_path);
    assert!(matches!(
        coordinator.retry_admitted(
            &actor,
            &GatewayCapabilityProfile::task_only_v1().governed_target(),
            config.launch_catalog.default_workspace(),
            &brokered_core_runtime(),
            RetryTask {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("forbidden-terminal-retry").unwrap(),
                task_id: queued.task_id,
                previous_run_id,
                expected_revision: None,
            },
        ),
        Err(GatewayDaemonError::Protocol(_))
    ));

    let succeeded = coordinator
        .submit(&actor.actor_id, submit("succeeded-run"))
        .unwrap();
    let succeeded_run_id = succeeded.active_run_id.clone().unwrap();
    let (factory, _) = fake_factory([RuntimePoll::Succeeded]);
    let mut scheduler = TaskScheduler::open(
        &config.database_path,
        None,
        BoundedOpaque::new("worker-succeeded").unwrap(),
        factory,
    )
    .unwrap();
    let succeeded_at = now_ms().unwrap().saturating_add(1);
    scheduler.tick(succeeded_at).unwrap();
    assert!(matches!(
        scheduler.tick(succeeded_at + 1).unwrap(),
        SchedulerTick::Settled(TaskView {
            state: TaskState::Succeeded,
            ..
        })
    ));
    assert!(matches!(
        coordinator.retry_admitted(
            &actor,
            &GatewayCapabilityProfile::task_only_v1().governed_target(),
            config.launch_catalog.default_workspace(),
            &brokered_core_runtime(),
            RetryTask {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("forbidden-succeeded-retry").unwrap(),
                task_id: succeeded.task_id,
                previous_run_id: succeeded_run_id,
                expected_revision: None,
            },
        ),
        Err(GatewayDaemonError::Protocol(_))
    ));

    let cancelled = coordinator
        .submit(&actor.actor_id, submit("cancelled-run"))
        .unwrap();
    let cancelled_run_id = cancelled.active_run_id.clone().unwrap();
    let cancelled = coordinator
        .cancel(
            &actor.actor_id,
            CancelTask {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("cancel-before-retry").unwrap(),
                task_id: cancelled.task_id,
                run_id: cancelled_run_id.clone(),
                expected_revision: Some(cancelled.revision),
            },
        )
        .unwrap();
    assert_eq!(cancelled.state, TaskState::Cancelled);
    assert!(matches!(
        coordinator.retry_admitted(
            &actor,
            &GatewayCapabilityProfile::task_only_v1().governed_target(),
            config.launch_catalog.default_workspace(),
            &brokered_core_runtime(),
            RetryTask {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("forbidden-cancelled-retry").unwrap(),
                task_id: cancelled.task_id,
                previous_run_id: cancelled_run_id,
                expected_revision: None,
            },
        ),
        Err(GatewayDaemonError::Protocol(_))
    ));
}

#[test]
fn scheduler_forwards_running_cancel_before_polling_again() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_id_for_uid(&installation, 1000).unwrap();
    let queued = coordinator
        .submit(&actor, submit("scheduled-cancel"))
        .unwrap();
    let (factory, cancellations) = fake_factory([RuntimePoll::Pending]);
    let mut scheduler = TaskScheduler::open(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-cancel").unwrap(),
        factory,
    )
    .unwrap();
    let started_at = now_ms().unwrap().saturating_add(1);
    scheduler.tick(started_at).unwrap();
    let running = coordinator.get(&actor, &queued.task_id).unwrap();
    let requested = coordinator
        .cancel(
            &actor,
            CancelTask {
                request_id: RequestId::new(),
                idempotency_key: IdempotencyKey::new("cancel-running").unwrap(),
                task_id: queued.task_id.clone(),
                run_id: queued.active_run_id.unwrap(),
                expected_revision: Some(running.revision),
            },
        )
        .unwrap();
    assert_eq!(requested.state, TaskState::Running);

    assert!(matches!(
        scheduler.tick(started_at + 1).unwrap(),
        SchedulerTick::Settled(TaskView {
            state: TaskState::Cancelled,
            ..
        })
    ));
    assert_eq!(cancellations.load(Ordering::Relaxed), 1);
}

#[test]
fn scheduler_cancels_runtime_when_start_ack_is_fenced() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_id_for_uid(&installation, 1000).unwrap();
    let queued = coordinator
        .submit(&actor, submit("start-ack-fenced"))
        .unwrap();
    let (mut factory, cancellations) = fake_factory([RuntimePoll::Pending]);
    factory.ack_sabotage_path = Some(database_path.clone());
    let mut scheduler = TaskScheduler::open(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-ack-failure").unwrap(),
        factory,
    )
    .unwrap();

    assert!(matches!(
        scheduler.tick(now_ms().unwrap().saturating_add(1)),
        Err(GatewayDaemonError::Store(
            StoreError::GenerationFenced { .. }
        ))
    ));
    assert_eq!(cancellations.load(Ordering::Relaxed), 1);
    assert_eq!(
        coordinator.get(&actor, &queued.task_id).unwrap().state,
        TaskState::Failed
    );
}

#[test]
fn second_scheduler_cannot_redeliver_a_started_run() {
    let root = private_tempdir();
    let database_path = root.path().join("gateway.db");
    let installation = InstallationId::new();
    let mut coordinator =
        TaskCoordinator::open(&database_path, Some(installation.clone())).unwrap();
    let actor = actor_id_for_uid(&installation, 1000).unwrap();
    coordinator
        .submit(&actor, submit("single-delivery"))
        .unwrap();
    let (first_factory, _) = fake_factory([RuntimePoll::Pending]);
    let (second_factory, _) = fake_factory([RuntimePoll::Pending]);
    let mut first = TaskScheduler::open(
        &database_path,
        Some(installation.clone()),
        BoundedOpaque::new("worker-first").unwrap(),
        first_factory,
    )
    .unwrap();
    let mut second = TaskScheduler::open(
        &database_path,
        Some(installation),
        BoundedOpaque::new("worker-second").unwrap(),
        second_factory,
    )
    .unwrap();
    let started_at = now_ms().unwrap().saturating_add(1);
    assert!(matches!(
        first.tick(started_at).unwrap(),
        SchedulerTick::Started(_)
    ));
    assert_eq!(second.tick(started_at + 1).unwrap(), SchedulerTick::Idle);
}
