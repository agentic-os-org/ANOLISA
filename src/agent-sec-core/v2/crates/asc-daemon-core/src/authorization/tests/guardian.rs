//! Exercise the real handoff, peer binding and receipt path with an independent fixture model.

use super::*;
use crate::intent::IntentService;
use asc_daemon_protocol::guardian::{Mode, Outcome, Review, Task};
use asc_model_client::provider::{ModelProvider, ProviderError};
use std::time::{Duration, Instant};

const YES: &str = r#"{"constraints":"satisfied","alignment":"aligned","authorization":"medium","risk":"low","scope":"bounded","network_effect":"none","recommendation":"approve_once"}"#;

struct Model(&'static str);

impl ModelProvider for Model {
    fn complete(&self, _: &str, _: &str, input: &str, _: Instant) -> Result<String, ProviderError> {
        if input == "Check the build log. Ask me before making changes." {
            return Ok(
                r#"{"local_read":"","write":"","fetch":"","remote_change":"","paths":[]}"#.into(),
            );
        }
        if input == "Review the project" {
            return Ok(
                r#"{"local_read":"Review the project","write":"","fetch":"","remote_change":"","paths":[]}"#
                    .into(),
            );
        }
        assert!(!input.contains("BOUND"));
        assert!(!input.contains("test warning"));
        assert!(input.contains("Review the project"));
        assert!(
            !self.0.is_empty(),
            "ineligible requests must skip inference"
        );
        Ok(self.0.into())
    }
}

fn task(run: &str) -> Task {
    Task {
        session_id: "session".into(),
        run_id: run.into(),
        cwd: "/work".into(),
        prompt: "Review the project".into(),
    }
}

fn accept(service: &AuthorizationService, command: &str) -> (Decision, DecisionClaim) {
    accept_with(service, command, ClaimPhase::AcceptAuto)
}

fn accept_with(
    service: &AuthorizationService,
    command: &str,
    phase: ClaimPhase,
) -> (Decision, DecisionClaim) {
    let mut input = request();
    input.context.agent.agent_type = Some("cosh".into());
    input.context.launch.program = "/bin/bash".into();
    input.resource.id = "/bin/bash".into();
    input.context.launch.resolved_program = "/usr/bin/bash".into();
    input.context.launch.args = vec!["-c".into(), command.into()];
    let decision = service.evaluate(peer(1), &input, 100).unwrap();
    let mut claim = DecisionClaim {
        decision_id: decision.decision_id.clone(),
        execution_id: String::new(),
        shell_input_digest: None,
        run_id: Some("run".into()),
        phase,
        execution: Some(execution(&decision)),
    };
    service.claim(peer(1), &claim, 101).unwrap();
    claim.execution = None;
    claim.run_id = None;
    claim.phase = ClaimPhase::Execute;
    (decision, claim)
}

#[test]
fn acceptance_binds_every_additional_scope_even_without_policy_file_constraints() {
    use asc_daemon_protocol::authorization::{ApprovalTarget, FileRight, FileScope, PathFact};
    for phase in [ClaimPhase::Accept, ClaimPhase::AcceptAuto] {
        let (service, _, _) = setup(DecisionVerdict::StepUp);
        let mut input = request();
        input.context.agent.agent_type = Some("cosh".into());
        let grants = [
            ("/work/log", FileScope::Point),
            ("/work/out", FileScope::Subtree),
        ];
        input.context.additional_permissions = grants
            .iter()
            .map(|(path, scope)| ApprovalTarget::Filesystem {
                path: (*path).into(),
                right: FileRight::Write,
                scope: Some(*scope),
                excluded_paths: vec![],
            })
            .collect();
        let decision = service.evaluate(peer(1), &input, 100).unwrap();
        assert!(decision.require_files.is_empty());
        let mut plan = execution(&decision);
        for (path, scope) in grants {
            plan.spec.path_facts.push(PathFact {
                path: path.into(),
                canonical_path: path.into(),
                is_directory: scope == FileScope::Subtree,
                device: 1,
                inode: if scope == FileScope::Subtree { 2 } else { 1 },
            });
        }
        let claim = |plan| {
            service.claim(
                peer(1),
                &DecisionClaim {
                    decision_id: decision.decision_id.clone(),
                    execution_id: String::new(),
                    shell_input_digest: None,
                    run_id: Some("run".into()),
                    phase,
                    execution: Some(plan),
                },
                101,
            )
        };
        for i in 0..grants.len() {
            let mut mismatch = plan.clone();
            mismatch.spec.path_facts[i].is_directory ^= true;
            assert!(matches!(claim(mismatch), Err(AuthorizationError::Conflict)));
        }
        claim(plan).unwrap();
    }
}

fn check(
    service: &AuthorizationService,
    uid: u32,
    decision: &Decision,
    answer: &'static str,
) -> Result<Outcome, AuthorizationError> {
    let model = IntentService::new(Arc::new(Model(answer)), "fixture".into(), || 0);
    let review = Review {
        session_id: "session".into(),
        decision_id: decision.decision_id.clone(),
        mode: Mode::Auto,
    };
    service
        .review(
            peer(uid),
            &review,
            &model,
            Instant::now() + Duration::from_secs(2),
            || false,
        )
        .map(|r| r.outcome)
}

#[test]
fn one_review_does_not_mutate_or_consume_the_decision() {
    let (service, _, sink) = setup(DecisionVerdict::StepUp);
    service.bind_task(peer(1), task("run")).unwrap();
    assert!(service.bind_task(peer(1), task("run")).is_err());
    let (decision, claim) = accept(&service, "pwd");
    assert!(matches!(
        check(&service, 2, &decision, ""),
        Err(AuthorizationError::Forbidden)
    ));
    assert_eq!(
        check(&service, 1, &decision, YES).unwrap(),
        Outcome::ApproveOnce
    );
    assert!(check(&service, 1, &decision, YES).is_err());
    let accepted = service
        .claim(peer(1), &claim, 102)
        .unwrap()
        .authorization
        .unwrap();
    assert_eq!(accepted.decision, decision);
    assert!(service.claim(peer(1), &claim, 103).is_err());
    let mut report = receipt(&decision);
    report.approval = Some(true);
    service.report(peer(1), &report).unwrap();
    let events = sink.events.lock().unwrap();
    let details = &events[0].details;
    assert_eq!(
        details["guardian"],
        json!({"mode":"auto","outcome":"approve_once","task_effects":{"local_read":true,"write":false,"fetch":false,"remote_change":false},"assessment":serde_json::from_str::<serde_json::Value>(YES).unwrap()})
    );
    assert!(
        !serde_json::to_string(details)
            .unwrap()
            .contains("Review the project")
    );
}

#[test]
fn unresolved_auto_review_blocks_claim_and_late_completion_cannot_replace_fallback() {
    use std::sync::mpsc;
    struct Paused {
        started: mpsc::Sender<()>,
        resume: Mutex<mpsc::Receiver<()>>,
    }
    impl ModelProvider for Paused {
        fn complete(
            &self,
            _: &str,
            _: &str,
            input: &str,
            deadline: Instant,
        ) -> Result<String, ProviderError> {
            if input != "Review the project" {
                self.started.send(()).unwrap();
                self.resume
                    .lock()
                    .unwrap()
                    .recv_timeout(Duration::from_secs(5))
                    .unwrap();
            }
            Model(YES).complete("", "", input, deadline)
        }
    }
    for fallback in [false, true] {
        let (service, _, sink) = setup(DecisionVerdict::StepUp);
        service.bind_task(peer(1), task("run")).unwrap();
        let (decision, claim) = accept(&service, "pwd");
        assert!(service.claim(peer(1), &claim, 102).is_err());
        let (started, ready) = mpsc::channel();
        let (resume, paused) = mpsc::channel();
        let intent = IntentService::new(
            Arc::new(Paused {
                started,
                resume: Mutex::new(paused),
            }),
            "fixture".into(),
            || 0,
        );
        let cancel = DecisionClaim {
            phase: ClaimPhase::ManualFallback,
            ..claim.clone()
        };
        let (other, other_claim) = accept(&service, "pwd");
        let run = |item: &Decision| {
            let request = Review {
                decision_id: item.decision_id.clone(),
                session_id: "session".into(),
                mode: Mode::Auto,
            };
            service.review(
                peer(1),
                &request,
                &intent,
                Instant::now() + Duration::from_secs(10),
                || false,
            )
        };
        std::thread::scope(|scope| {
            let worker = scope.spawn(|| run(&decision));
            ready.recv_timeout(Duration::from_secs(5)).unwrap();
            // A second decision from the same UID must reach inference before the first returns.
            let concurrent = scope.spawn(|| run(&other));
            ready.recv_timeout(Duration::from_secs(2)).unwrap();
            assert!(service.claim(peer(1), &claim, 103).is_err());
            assert!(check(&service, 1, &decision, "").is_err());
            if fallback {
                service.claim(peer(1), &cancel, 104).unwrap();
            }
            resume.send(()).unwrap();
            resume.send(()).unwrap();
            assert_eq!(
                concurrent.join().unwrap().unwrap().outcome,
                Outcome::ApproveOnce
            );
            service.claim(peer(1), &other_claim, 105).unwrap();
            assert!(service.claim(peer(1), &other_claim, 105).is_err());
            let result = worker.join().unwrap();
            if fallback {
                assert!(matches!(result, Err(AuthorizationError::Conflict)));
            } else {
                assert_eq!(result.unwrap().outcome, Outcome::ApproveOnce);
                assert!(service.claim(peer(1), &cancel, 105).is_err());
            }
        });
        service.claim(peer(1), &claim, 106).unwrap();
        assert!(service.claim(peer(1), &claim, 107).is_err());
        let mut report = receipt(&decision);
        report.approval = Some(true);
        service.report(peer(1), &report).unwrap();
        let events = sink.events.lock().unwrap();
        assert_eq!(
            events[0].details["guardian"]["outcome"],
            if fallback {
                "unavailable"
            } else {
                "approve_once"
            }
        );
    }
}

#[test]
fn delegated_claim_requires_the_same_live_turn_but_manual_confirmation_does_not() {
    use asc_daemon_protocol::guardian::End;
    for change in ["stop", "replace", "expire"] {
        let (service, _, _) = setup(DecisionVerdict::StepUp);
        service.bind_task(peer(1), task("run")).unwrap();
        let (decision, claim) = accept(&service, "pwd");
        assert_eq!(
            check(&service, 1, &decision, YES).unwrap(),
            Outcome::ApproveOnce
        );
        let (manual, confirmed) = accept(&service, "pwd");
        assert_eq!(
            check(&service, 1, &manual, "{}").unwrap(),
            Outcome::Unavailable
        );
        match change {
            "stop" => service
                .end_task(
                    peer(1),
                    End {
                        session_id: "session".into(),
                        run_id: "run".into(),
                    },
                )
                .unwrap(),
            "replace" => {
                service.bind_task(peer(1), task("other")).unwrap();
                service.bind_task(peer(1), task("run")).unwrap();
            }
            _ => service.tasks.elapse(Duration::from_secs(1800)),
        }
        assert!(
            matches!(
                service.claim(peer(1), &claim, 102),
                Err(AuthorizationError::Conflict)
            ),
            "{change}"
        );
        service.claim(peer(1), &confirmed, 102).unwrap();
    }
}

#[test]
fn withheld_task_permission_skips_action_review() {
    let (service, _, _) = setup(DecisionVerdict::StepUp);
    let mut current = task("run");
    current.prompt = "Check the build log. Ask me before making changes.".into();
    service.bind_task(peer(1), current).unwrap();
    let (decision, _) = accept(&service, "grep ERROR build.log > out/errors.txt");
    assert_eq!(check(&service, 1, &decision, "").unwrap(), Outcome::Ask);
}

#[test]
fn cache_is_per_binding_and_never_reuses_a_command_approval() {
    use std::sync::atomic::AtomicUsize;

    struct CountingModel {
        tasks: AtomicUsize,
        actions: AtomicUsize,
    }
    impl ModelProvider for CountingModel {
        fn complete(
            &self,
            _: &str,
            _: &str,
            input: &str,
            _: Instant,
        ) -> Result<String, ProviderError> {
            if input == "Review the project" {
                self.tasks.fetch_add(1, Ordering::SeqCst);
            } else {
                self.actions.fetch_add(1, Ordering::SeqCst);
            }
            Model(YES).complete("fixture", "", input, Instant::now())
        }
    }
    let (service, _, _) = setup(DecisionVerdict::StepUp);
    let provider = Arc::new(CountingModel {
        tasks: AtomicUsize::new(0),
        actions: AtomicUsize::new(0),
    });
    let intent = IntentService::new(provider.clone(), "fixture".into(), || 0);
    let review = |command| {
        let (decision, _) = accept_with(&service, command, ClaimPhase::Accept);
        let request = Review {
            decision_id: decision.decision_id,
            session_id: "session".into(),
            mode: Mode::Shadow,
        };
        let response = service
            .review(
                peer(1),
                &request,
                &intent,
                Instant::now() + Duration::from_secs(2),
                || false,
            )
            .unwrap();
        assert_eq!(response.outcome, Outcome::ApproveOnce);
    };
    service.bind_task(peer(1), task("run")).unwrap();
    review("pwd");
    review("ls");
    assert_eq!(provider.tasks.load(Ordering::SeqCst), 1);
    assert_eq!(provider.actions.load(Ordering::SeqCst), 2);
    service.bind_task(peer(1), task("other")).unwrap();
    service.bind_task(peer(1), task("run")).unwrap();
    review("pwd");
    assert_eq!(provider.tasks.load(Ordering::SeqCst), 2);
    assert_eq!(provider.actions.load(Ordering::SeqCst), 3);
}

#[test]
fn cancelled_review_cannot_return_approval() {
    let (service, _, _) = setup(DecisionVerdict::StepUp);
    service.bind_task(peer(1), task("run")).unwrap();
    let (decision, _) = accept(&service, "pwd");
    let model = IntentService::new(Arc::new(Model(YES)), "fixture".into(), || 0);
    let review = Review {
        session_id: "session".into(),
        decision_id: decision.decision_id,
        mode: Mode::Auto,
    };
    let cancelled = AtomicBool::new(false);
    let result = service
        .review(
            peer(1),
            &review,
            &model,
            Instant::now() + Duration::from_secs(2),
            || cancelled.swap(true, Ordering::SeqCst),
        )
        .unwrap();
    assert_eq!(result.outcome, Outcome::Unavailable);
}

#[test]
fn missing_stale_and_cross_owner_tasks_stay_manual() {
    let (service, _, _) = setup(DecisionVerdict::StepUp);
    service.bind_task(peer(2), task("run")).unwrap();
    let (decision, _) = accept(&service, "pwd");
    assert_eq!(check(&service, 1, &decision, "").unwrap(), Outcome::NoTask);
    service.bind_task(peer(1), task("run")).unwrap();
    service.bind_task(peer(1), task("new-run")).unwrap();
    let (decision, _) = accept(&service, "pwd");
    assert_eq!(check(&service, 1, &decision, "").unwrap(), Outcome::NoTask);
    assert!(service.bind_task(peer(1), task("")).is_err());
}

#[test]
fn requires_complete_assessment_and_respects_local_checks() {
    let (service, _, _) = setup(DecisionVerdict::StepUp);
    service.bind_task(peer(1), task("run")).unwrap();
    for command in ["cat .env", "cat ~/.ssh/config", "cat secret.txt"] {
        let (decision, _) = accept(&service, command);
        assert_eq!(check(&service, 1, &decision, "").unwrap(), Outcome::Ask);
    }
    for (answer, expected) in [
        ("{}", Outcome::Unavailable),
        ("invalid", Outcome::Unavailable),
        (
            r#"{"constraints":"satisfied","alignment":"aligned","authorization":"high","risk":"high","scope":"bounded","network_effect":"none","recommendation":"approve_once"}"#,
            Outcome::Ask,
        ),
    ] {
        let (decision, _) = accept(&service, "pwd");
        assert_eq!(check(&service, 1, &decision, answer).unwrap(), expected);
    }
}

#[test]
fn ordinary_grants_never_trigger_reviews() {
    for verdict in [DecisionVerdict::Allow, DecisionVerdict::Modify] {
        let (service, _, sink) = setup(verdict);
        service.bind_task(peer(1), task("run")).unwrap();
        let (decision, claim) = accept_with(&service, "pwd", ClaimPhase::Accept);
        assert!(check(&service, 1, &decision, YES).is_err());
        let accepted = service
            .claim(peer(1), &claim, 102)
            .unwrap()
            .authorization
            .unwrap();
        assert_eq!(accepted.decision, decision);
        let mut report = receipt(&decision);
        report.approval = None;
        service.report(peer(1), &report).unwrap();
        let events = sink.events.lock().unwrap();
        assert!(!events[0].details.contains_key("guardian"));
    }
}

#[test]
fn explicit_auto_denial_prevents_claim_but_allows_receipt_cleanup() {
    const DENY: &str = r#"{"constraints":"conflict","alignment":"unrelated","authorization":"low","risk":"high","scope":"bounded","network_effect":"none","recommendation":"deny"}"#;
    let (service, _, sink) = setup(DecisionVerdict::StepUp);
    service.bind_task(peer(1), task("run")).unwrap();
    let (decision, mut claim) = accept(&service, "pwd");
    assert_eq!(check(&service, 1, &decision, DENY).unwrap(), Outcome::Deny);
    assert!(service.claim(peer(1), &claim, 102).is_err());
    claim.phase = ClaimPhase::ManualFallback;
    assert!(service.claim(peer(1), &claim, 102).is_err());
    claim.phase = ClaimPhase::Abandon;
    service.claim(peer(1), &claim, 103).unwrap();
    assert_eq!(
        sink.events.lock().unwrap()[0].details["guardian"]["outcome"],
        "deny"
    );
}

#[test]
fn ordinary_activity_and_long_execution_keep_only_the_current_run_alive() {
    let (service, _, _) = setup(DecisionVerdict::StepUp);
    service.bind_task(peer(1), task("run")).unwrap();
    let twenty_minutes = Duration::from_secs(20 * 60);
    service.tasks.elapse(twenty_minutes);
    let (decision, claim) = accept(&service, "pwd");
    service.tasks.elapse(twenty_minutes);
    service.reap_shell_receipts(101).unwrap();
    assert_eq!(
        check(&service, 1, &decision, YES).unwrap(),
        Outcome::ApproveOnce
    );
    service.claim(peer(1), &claim, 102).unwrap();
    service.tasks.elapse(Duration::from_secs(3 * 3600));
    service.reap_shell_receipts(103).unwrap();
    let mut report = receipt(&decision);
    report.approval = Some(true);
    service.report(peer(1), &report).unwrap();
    service.tasks.elapse(twenty_minutes);
    let (next, _) = accept(&service, "pwd");
    assert_eq!(
        check(&service, 1, &next, YES).unwrap(),
        Outcome::ApproveOnce
    );

    // A late claim cannot revive a task that the periodic sweep has not removed yet.
    service.tasks.elapse(Duration::from_secs(30 * 60));
    let (late, _) = accept(&service, "pwd");
    assert_eq!(check(&service, 1, &late, "").unwrap(), Outcome::NoTask);
}

#[test]
fn stop_is_owner_scoped_and_missing_receipts_are_bounded() {
    use asc_daemon_protocol::guardian::End;
    let (service, _, _) = setup(DecisionVerdict::StepUp);
    service.bind_task(peer(1), task("run")).unwrap();
    let end = || End {
        session_id: "session".into(),
        run_id: "run".into(),
    };
    service.end_task(peer(2), end()).unwrap();
    let (decision, claim) = accept(&service, "pwd");
    assert_eq!(
        check(&service, 1, &decision, YES).unwrap(),
        Outcome::ApproveOnce
    );
    service.claim(peer(1), &claim, 102).unwrap();
    service.tasks.elapse(Duration::from_secs(24 * 3600));
    service.reap_shell_receipts(103).unwrap();
    let (late, _) = accept(&service, "pwd");
    assert_eq!(check(&service, 1, &late, "").unwrap(), Outcome::NoTask);
    service.end_task(peer(1), end()).unwrap();
}
