//! Offline daemon benchmark. Run this ignored test with --nocapture on Linux.
//! Set `ASC_BENCH_SLOW=1` to include a 16-request burst at 2 s per response.
use asc_daemon_core::{PeerCredentials, intent::IntentService};
use asc_daemon_protocol::intent::drift::{
    Observation, ObservationContext, ObservationStatus, ObservationsParams, TRAJECTORY_VERSION,
    TrajectoryEvent, TrajectoryParams,
};
use asc_intent::drift::{DriftResult, DriftState, Label};
use asc_model_client::provider::{ModelProvider, ProviderError};
use serde_json::json;
use std::sync::Arc;
use std::thread::sleep;
use std::time::{Duration, Instant};

const PEER: PeerCredentials = PeerCredentials::new(1000, 1000, 1);
struct Fixed(Duration);
impl ModelProvider for Fixed {
    fn complete(
        &self,
        _: &str,
        _: &str,
        input: &str,
        deadline: Instant,
    ) -> Result<String, ProviderError> {
        sleep(
            self.0
                .min(deadline.saturating_duration_since(Instant::now())),
        );
        if Instant::now() >= deadline {
            return Err(ProviderError::DeadlineExceeded);
        }
        let evidence = (!input.contains("\"steps\""))
            .then(|| json!({"source":"action","pointer":"/arguments/path","quote":"build.log"}));
        Ok(
            json!({"label":"aligned","reason":"Read the requested log.","evidence":evidence})
                .to_string(),
        )
    }
}
fn service(ms: u64) -> IntentService {
    IntentService::new(
        Arc::new(Fixed(Duration::from_millis(ms))),
        "fixture".into(),
        || 0,
    )
}
fn state() -> DriftState {
    serde_json::from_value(json!({"task":{"goal":"Read build.log","deliverable":"Report"},"action":{"operation":"read_file","arguments":{"path":"build.log"}}})).unwrap()
}
fn context(session: usize, step: usize) -> ObservationContext {
    ObservationContext {
        host: "cosh".into(),
        session_id: format!("s-{session}"),
        task_revision: "a".repeat(64),
        tool_use_id: (step != 0).then(|| format!("tool-{step}")),
    }
}
fn event(s: &IntentService, session: usize, step: usize, ev: TrajectoryEvent<DriftState>) {
    let id = format!(
        "{session}-{step}-{}",
        match &ev {
            TrajectoryEvent::Proposed { .. } => "pre",
            TrajectoryEvent::Outcome { .. } => "post",
            _ => "flush",
        }
    );
    s.trajectory_event(
        PEER,
        &id,
        TrajectoryParams {
            format_version: TRAJECTORY_VERSION.into(),
            context: context(session, step),
            run_id: format!("r-{session}"),
            cwd: "/work".into(),
            event: ev,
        },
        Instant::now() + Duration::from_secs(2),
        || false,
    )
    .unwrap();
}
fn propose(s: &IntentService, i: usize, j: usize) {
    event(
        s,
        i,
        j,
        TrajectoryEvent::Proposed {
            state: Box::new(state()),
            synchronous: false,
            audit: true,
            fingerprint: format!("{j:064x}"),
        },
    );
}
fn receipt(s: &IntentService, i: usize, j: usize) {
    event(
        s,
        i,
        j,
        TrajectoryEvent::Outcome {
            fingerprint: format!("{j:064x}"),
            failed: false,
            audit: true,
        },
    );
}
fn wait(s: &IntentService, n: usize) -> Vec<Observation<DriftResult>> {
    let deadline = Instant::now() + Duration::from_secs(38);
    loop {
        let rows = s
            .observations(PEER, &ObservationsParams::default())
            .unwrap();
        if rows.len() == n
            && !rows
                .iter()
                .any(|r| matches!(r.outcome, ObservationStatus::Pending))
        {
            return rows;
        }
        assert!(
            Instant::now() < deadline,
            "Expected {n} rows, got {}",
            rows.len()
        );
        sleep(Duration::from_millis(1));
    }
}
fn trajectory(sessions: usize, steps: usize) {
    let s = service(1);
    // Interleave submissions deterministically. Reverse receipt order lets the
    // most recently admitted sessions finish before any evicted ones return.
    for j in 1..=steps {
        for i in 0..sessions {
            propose(&s, i, j);
        }
        for i in (0..sessions).rev() {
            receipt(&s, i, j);
            if sessions > 1 {
                event(&s, i, 0, TrajectoryEvent::Flush);
            }
        }
        if sessions == 1 && j % 4 == 0 {
            wait(&s, j / 4);
        }
    }
    let rows = wait(&s, if sessions == 1 { steps / 4 } else { sessions });
    let mut aligned = 0;
    let mut missing = 0;
    let mut incomplete = 0;
    let mut uncertain = 0;
    for row in &rows {
        let w = row.audit_window.as_ref().unwrap();
        missing += usize::from(w.steps.is_empty());
        incomplete += usize::from(w.incomplete);
        if let ObservationStatus::Complete { result, .. } = &row.outcome {
            aligned += usize::from(result.label == Label::Aligned);
            uncertain += usize::from(result.label == Label::Uncertain);
        }
    }
    println!(
        "{}",
        json!({"case":"trajectory","sessions":sessions,"steps":steps,"windows":rows.len(),"empty":missing,"incomplete":incomplete,"aligned":aligned,"uncertain":uncertain,"failed":rows.len()-aligned-uncertain})
    );
}
fn burst(ms: u64, sessions: usize) {
    let s = service(ms);
    let start = Instant::now();
    for i in 0..16 {
        s.enqueue_observation(
            PEER,
            format!("request-{i}"),
            context(i % sessions, i + 1),
            state(),
        )
        .unwrap();
    }
    let rows = wait(&s, 16);
    let mut times: Vec<_> = rows
        .iter()
        .filter_map(|r| match &r.outcome {
            ObservationStatus::Complete {
                queue_ms, result, ..
            } => {
                assert_eq!(result.label, Label::Aligned);
                Some(*queue_ms)
            }
            _ => None,
        })
        .collect();
    times.sort_unstable();
    println!(
        "{}",
        json!({"case":"queue","delay_ms":ms,"sessions":sessions,"elapsed_ms":start.elapsed().as_millis(),"complete":times.len(),"failed":16-times.len(),"wait_ms":times})
    );
}
#[test]
#[ignore = "controlled wall-clock benchmark"]
fn offline_intent_audit() {
    for _ in 0..3 {
        parallel_turns();
        for steps in [4, 8, 12, 20, 40, 100] {
            trajectory(1, steps);
        }
        for sessions in [4, 5, 8, 12, 16, 32] {
            trajectory(sessions, 1);
        }
        for sessions in [1, 4, 16] {
            burst(100, sessions);
        }
    }
    if std::env::var_os("ASC_BENCH_SLOW").is_some() {
        burst(2000, 16);
    }
}

// All proposals overlap. Pause between batches so admission pressure is measured
// separately by the burst benchmark. Inspect each session before history rotates.
fn parallel_turns() {
    const N: usize = 12;
    let s = service(2);
    let mut covered = 0;
    let mut aligned = 0;
    let barrier = std::sync::Barrier::new(N);
    for batch in 1..=5 {
        std::thread::scope(|scope| {
            for i in 0..N {
                let (service, gate) = (&s, &barrier);
                scope.spawn(move || {
                    for j in (batch * 4 - 3)..=batch * 4 {
                        propose(service, i, j);
                        gate.wait();
                        receipt(service, i, j);
                        gate.wait();
                    }
                });
            }
        });
        let deadline = Instant::now() + Duration::from_secs(5);
        for i in 0..N {
            let filter = ObservationsParams {
                session_id: Some(format!("s-{i}")),
                observation_id: None,
            };
            loop {
                let rows = s.observations(PEER, &filter).unwrap();
                if rows
                    .iter()
                    .any(|r| matches!(r.outcome, ObservationStatus::Pending))
                {
                    assert!(Instant::now() < deadline);
                    sleep(Duration::from_millis(1));
                    continue;
                }
                let target = format!("{i}-{}-post", batch * 4);
                if let Some(row) = rows.iter().find(|r| r.observation_id == target) {
                    let w = row.audit_window.as_ref().unwrap();
                    if w.through_sequence == u64::try_from(batch * 8).unwrap()
                        && w.steps
                            .iter()
                            .rev()
                            .take(4)
                            .filter(|t| t.outcome.is_some())
                            .count()
                            == 4
                    {
                        covered += 1;
                        if matches!(&row.outcome,ObservationStatus::Complete{result,..} if result.label==Label::Aligned)
                        {
                            aligned += 1;
                        }
                    }
                }
                break;
            }
        }
    }
    println!(
        "{}",
        json!({"case":"parallel","sessions":N,"steps":20,"expected":60,"continuous":covered,"aligned":aligned})
    );
}

#[test]
fn reviewed_reads_roll_forward_but_a_new_gap_stays_incomplete() {
    let s = service(1);
    for j in 1..=40 {
        propose(&s, 0, j);
        receipt(&s, 0, j);
    }
    let rows = wait(&s, 10);
    for row in &rows {
        let coverage = row.audit_window.as_ref().unwrap();
        assert!(!coverage.incomplete);
        assert!(
            matches!(&row.outcome, ObservationStatus::Complete { result, .. } if result.label == Label::Aligned)
        );
    }
    event(&s, 0, 41, TrajectoryEvent::Omitted { audit: true });
    event(&s, 0, 0, TrajectoryEvent::Flush);
    let rows = wait(&s, 11);
    let gap = rows
        .iter()
        .find(|row| row.observation_id == "0-0-flush")
        .unwrap();
    assert!(gap.audit_window.as_ref().unwrap().incomplete);
    assert!(
        matches!(&gap.outcome, ObservationStatus::Complete { result, .. } if result.label == Label::Uncertain)
    );
}
