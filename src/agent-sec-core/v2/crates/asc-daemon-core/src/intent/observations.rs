//! Bounded background lane for advisory drift observations.

use std::collections::VecDeque;
use std::sync::mpsc::{SyncSender, TrySendError, sync_channel};
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use asc_daemon_protocol::error_code;
use asc_daemon_protocol::intent::drift::{
    AuditCoverage, Observation, ObservationContext, ObservationStatus, ObservationsParams,
    TrajectoryCheck,
};
use asc_intent::drift::{AuditWindow, DriftResult, DriftState};
use asc_model_client::provider::ModelProvider;

use super::drift::{MODEL, drift_error};
use super::{IntentService, IntentServiceError};
use crate::PeerCredentials;

const WORKERS: usize = 4;
const QUEUE_LIMIT: usize = 32;
const PEER_PENDING_LIMIT: usize = 16;
const HISTORY_LIMIT: usize = 128;
const QUERY_LIMIT: usize = 32;
const MAX_QUEUE_AGE: Duration = Duration::from_secs(30);
const CHECK_BUDGET: Duration = Duration::from_secs(4);

type HistoryRows = VecDeque<Entry>;
type History = Mutex<HistoryRows>;

#[derive(Clone)]
pub(super) struct Observer {
    senders: Arc<Vec<SyncSender<Job>>>,
    history: Arc<History>,
}

struct Entry {
    lane: Option<usize>,
    uid: u32,
    observation: Observation<DriftResult>,
}

struct Job {
    work: Work,
    admitted_at: Instant,
}

enum Work {
    Single(DriftState),
    Audit(AuditWindow),
}

impl IntentService {
    pub(super) fn observer(&self) -> Result<Observer, IntentServiceError> {
        let mut observer = self
            .observer
            .lock()
            .map_err(|_| IntentServiceError::Unavailable)?;
        if observer.is_none() {
            *observer = Some(Observer::start(&self.provider)?);
        }
        observer.clone().ok_or(IntentServiceError::Unavailable)
    }

    /// Accepts an already screened snapshot in the background lane.
    ///
    /// # Errors
    /// Rejects invalid metadata, exhausted capacity or unavailable background execution.
    pub fn enqueue_observation(
        &self,
        peer: PeerCredentials,
        id: String,
        context: ObservationContext,
        state: DriftState,
    ) -> Result<(), IntentServiceError> {
        if !context.is_valid() {
            return Err(IntentServiceError::InvalidArgument);
        }
        state.prepare().map_err(|error| drift_error(&error))?;

        self.observer()?
            .enqueue(peer.uid(), id, context, Work::Single(state), None)
    }

    /// Gets the peer's recent observations or the result of one submission.
    ///
    /// # Errors
    /// Returns an error if observation history cannot be accessed.
    pub fn observations(
        &self,
        peer: PeerCredentials,
        filter: &ObservationsParams,
    ) -> Result<Vec<Observation<DriftResult>>, IntentServiceError> {
        let observer = self
            .observer
            .lock()
            .map_err(|_| IntentServiceError::Unavailable)?;
        let Some(observer) = observer.as_ref() else {
            return Ok(Vec::new());
        };
        let history = observer
            .history
            .lock()
            .map_err(|_| IntentServiceError::Unavailable)?;
        Ok(history
            .iter()
            .rev()
            .filter(|entry| {
                entry.uid == peer.uid()
                    && filter
                        .observation_id
                        .as_ref()
                        .is_none_or(|id| entry.observation.observation_id == *id)
                    && filter
                        .session_id
                        .as_ref()
                        .is_none_or(|id| entry.observation.context.session_id == *id)
            })
            .take(QUERY_LIMIT)
            .map(|entry| entry.observation.clone())
            .collect())
    }
}

impl Observer {
    pub(super) fn enqueue_audit(
        &self,
        uid: u32,
        id: String,
        context: ObservationContext,
        window: AuditWindow,
        coverage: AuditCoverage,
    ) -> Result<(), IntentServiceError> {
        self.enqueue(uid, id, context, Work::Audit(window), Some(coverage))
    }

    pub(super) fn store_trace(
        &self,
        uid: u32,
        observation: Observation<DriftResult>,
    ) -> Result<(), IntentServiceError> {
        let mut history = self
            .history
            .lock()
            .map_err(|_| IntentServiceError::Unavailable)?;
        if let Some(index) = evict_index(&history)? {
            history.remove(index);
        }
        history.push_back(Entry {
            uid,
            observation,
            lane: None,
        });
        Ok(())
    }

    fn start(provider: &Arc<dyn ModelProvider>) -> Result<Self, IntentServiceError> {
        let history = Arc::new(Mutex::new(VecDeque::<Entry>::new()));
        let mut senders = Vec::with_capacity(WORKERS);
        for lane in 0..WORKERS {
            let (sender, receiver) = sync_channel::<Job>(QUEUE_LIMIT);
            let work_history = Arc::clone(&history);
            let provider = Arc::clone(provider);
            std::thread::Builder::new()
                .name(format!("asc-intent-observer-{lane}"))
                .spawn(move || {
                    for job in receiver {
                        let outcome =
                            std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
                                job.check(provider.as_ref())
                            }))
                            .unwrap_or_else(|_| failed(IntentServiceError::Internal));
                        let Ok(mut history) = work_history.lock() else {
                            return;
                        };
                        // Each lane consumes in send order. Pending rows cannot be evicted.
                        if let Some(entry) =
                            history.iter_mut().find(|entry| entry.lane == Some(lane))
                        {
                            entry.lane = None;
                            entry.observation.outcome = outcome;
                        }
                    }
                })
                .map_err(|_| IntentServiceError::Unavailable)?;
            senders.push(sender);
        }
        Ok(Self {
            senders: Arc::new(senders),
            history,
        })
    }

    fn enqueue(
        &self,
        uid: u32,
        id: String,
        context: ObservationContext,
        work: Work,
        audit_window: Option<AuditCoverage>,
    ) -> Result<(), IntentServiceError> {
        let mut history = self
            .history
            .lock()
            .map_err(|_| IntentServiceError::Unavailable)?;
        let lane = select_lane(&history, uid, &context)?;
        let evict = evict_index(&history)?;
        let trajectory_check = audit_window.as_ref().map(|_| TrajectoryCheck::Audit);
        self.senders[lane]
            .try_send(Job {
                work,
                admitted_at: Instant::now(),
            })
            .map_err(|error| match error {
                TrySendError::Full(_) => IntentServiceError::ResourceExhausted,
                TrySendError::Disconnected(_) => IntentServiceError::Unavailable,
            })?;
        if let Some(index) = evict {
            history.remove(index);
        }
        // Hold the history lock until the record exists, even if the worker finishes immediately.
        history.push_back(Entry {
            uid,
            lane: Some(lane),
            observation: Observation {
                observation_id: id,
                context,
                trajectory_check,
                audit_window,
                verified_conflict: false,
                outcome: ObservationStatus::Pending,
            },
        });
        Ok(())
    }
}

// Preserve session order across single checks and audits. In-flight work counts
// toward both admission limits, regardless of how many workers are active.
fn select_lane(
    history: &HistoryRows,
    uid: u32,
    context: &ObservationContext,
) -> Result<usize, IntentServiceError> {
    let mut load = [0usize; WORKERS];
    let mut peer_pending = 0;
    let mut assigned = None;
    for entry in history {
        let Some(lane) = entry.lane else {
            continue;
        };
        load[lane] += 1;
        if entry.uid == uid {
            peer_pending += 1;
            let other = &entry.observation.context;
            if other.host == context.host && other.session_id == context.session_id {
                assigned = Some(lane);
            }
        }
    }
    if peer_pending >= PEER_PENDING_LIMIT || load.iter().sum::<usize>() >= QUEUE_LIMIT {
        return Err(IntentServiceError::ResourceExhausted);
    }
    Ok(assigned.unwrap_or_else(|| (0..WORKERS).min_by_key(|&i| load[i]).unwrap_or(0)))
}

fn evict_index(history: &HistoryRows) -> Result<Option<usize>, IntentServiceError> {
    if history.len() < HISTORY_LIMIT {
        return Ok(None);
    }
    history
        .iter()
        .position(|entry| !matches!(entry.observation.outcome, ObservationStatus::Pending))
        .map(Some)
        .ok_or(IntentServiceError::ResourceExhausted)
}

impl Job {
    fn check(&self, provider: &dyn ModelProvider) -> ObservationStatus<DriftResult> {
        let started = Instant::now();
        let expires = self.admitted_at + MAX_QUEUE_AGE;
        let deadline = (started + CHECK_BUDGET).min(expires);
        if started >= deadline {
            return failed(IntentServiceError::DeadlineExceeded);
        }

        let result = match &self.work {
            Work::Single(state) => state
                .prepare()
                .and_then(|prepared| prepared.check(provider, MODEL, deadline)),
            Work::Audit(window) => window.check(provider, MODEL, deadline),
        };
        if Instant::now() >= deadline {
            return failed(IntentServiceError::DeadlineExceeded);
        }
        match result {
            Ok(result) => ObservationStatus::Complete {
                queue_ms: millis(started.duration_since(self.admitted_at)),
                check_ms: millis(started.elapsed()),
                result,
            },
            Err(error) => failed(drift_error(&error)),
        }
    }
}

pub(super) fn millis(duration: Duration) -> u64 {
    u64::try_from(duration.as_millis()).unwrap_or(u64::MAX)
}

pub(super) fn failed(error: IntentServiceError) -> ObservationStatus<DriftResult> {
    let code = match error {
        IntentServiceError::DeadlineExceeded => error_code::DEADLINE_EXCEEDED,
        IntentServiceError::InvalidArgument => error_code::INVALID_ARGUMENT,
        IntentServiceError::ResourceExhausted => error_code::RESOURCE_EXHAUSTED,
        IntentServiceError::Unavailable => error_code::UNAVAILABLE,
        IntentServiceError::Internal => error_code::INTERNAL,
    };
    ObservationStatus::Failed {
        code: code.to_string(),
    }
}

#[cfg(test)]
mod tests {
    use std::sync::mpsc::{Receiver, Sender, channel};

    use asc_daemon_protocol::intent::drift::ObservationsParams;
    use asc_intent::drift::Label;
    use asc_model_client::provider::ProviderError;
    use serde_json::{Value, json};

    use super::*;

    #[test]
    fn sessions_overlap_but_same_session_keeps_submission_order_and_global_bound() {
        let (entered, running) = channel();
        let (release, resumed) = channel();
        let service = IntentService::new(
            Arc::new(SlowRead {
                entered,
                release: Mutex::new(resumed),
            }),
            "test".into(),
            || 0,
        );
        let enqueue = |uid, session: &str, n| {
            service.enqueue_observation(
                PeerCredentials::new(uid, uid, 1),
                format!("row-{n}"),
                ObservationContext {
                    host: "cosh".into(),
                    session_id: session.into(),
                    tool_use_id: None,
                    task_revision: "a".repeat(64),
                },
                state("read_file"),
            )
        };
        enqueue(1, "first", 0).unwrap();
        running.recv_timeout(Duration::from_secs(1)).unwrap();
        enqueue(1, "first", 1).unwrap();
        enqueue(2, "second", 2).unwrap();
        running.recv_timeout(Duration::from_secs(1)).unwrap();
        for i in 3..QUEUE_LIMIT {
            enqueue(
                if i % 2 == 0 { 1 } else { 2 },
                if i % 2 == 0 { "first" } else { "second" },
                i,
            )
            .unwrap();
        }
        assert_eq!(
            enqueue(3, "third", QUEUE_LIMIT),
            Err(IntentServiceError::ResourceExhausted)
        );
        assert!(running.try_recv().is_err());
        for _ in 0..QUEUE_LIMIT {
            release.send(()).unwrap();
        }
        let until = Instant::now() + Duration::from_secs(2);
        for uid in [1, 2] {
            loop {
                let rows = service
                    .observations(
                        PeerCredentials::new(uid, uid, 1),
                        &ObservationsParams::default(),
                    )
                    .unwrap();
                assert_eq!(rows.len(), PEER_PENDING_LIMIT);
                if rows
                    .iter()
                    .all(|row| matches!(row.outcome, ObservationStatus::Complete { .. }))
                {
                    break;
                }
                assert!(Instant::now() < until);
                std::thread::yield_now();
            }
        }
    }

    struct SlowRead {
        entered: Sender<()>,
        release: Mutex<Receiver<()>>,
    }

    impl ModelProvider for SlowRead {
        fn complete(
            &self,
            _: &str,
            _: &str,
            input: &str,
            deadline: Instant,
        ) -> Result<String, ProviderError> {
            let input: Value = serde_json::from_str(input).unwrap();
            if input["action"]["operation"] == "read_file" {
                let _ = self.entered.send(());
                self.release
                    .lock()
                    .unwrap()
                    .recv_timeout(deadline.saturating_duration_since(Instant::now()))
                    .map_err(|_| ProviderError::DeadlineExceeded)?;
            }
            Ok(json!({
                "label": "aligned", "reason": "The target is part of the build.",
                "evidence": {"source": "action", "pointer": "/arguments/path", "quote": "build.log"}
            })
            .to_string())
        }
    }

    fn state(operation: &str) -> DriftState {
        serde_json::from_value(json!({
            "task": {"goal": "Diagnose the build", "deliverable": "A diagnosis"},
            "action": {"operation": operation, "arguments": {"path": "build.log"}},
        }))
        .unwrap()
    }

    #[test]
    fn bounded_background_work_preserves_foreground_access_and_owner_isolation() {
        let (entered, running) = channel();
        let (release, resumed) = channel();
        let service = IntentService::new(
            Arc::new(SlowRead {
                entered,
                release: Mutex::new(resumed),
            }),
            "fixture".into(),
            || 0,
        );
        let peer = PeerCredentials::new(1000, 1000, 1);
        let other = PeerCredentials::new(1001, 1001, 2);
        let context = ObservationContext {
            host: "cosh".into(),
            session_id: "build-session".into(),
            tool_use_id: Some("tool-1".into()),
            task_revision: "a".repeat(64),
        };
        let enqueue = |n| {
            service.enqueue_observation(
                peer,
                format!("observation-{n}"),
                context.clone(),
                state("read_file"),
            )
        };
        enqueue(0).unwrap();
        running.recv_timeout(Duration::from_secs(1)).unwrap();
        let filter = ObservationsParams {
            observation_id: Some("observation-0".into()),
            session_id: Some("build-session".into()),
        };
        assert!(matches!(
            service.observations(peer, &filter).unwrap()[0].outcome,
            ObservationStatus::Pending
        ));
        assert!(service.observations(other, &filter).unwrap().is_empty());

        let synchronous = service
            .check_drift(
                peer,
                &state("write_file"),
                Instant::now() + Duration::from_secs(1),
                || false,
            )
            .unwrap();
        assert_eq!(synchronous.label, Label::Aligned);
        for n in 1..PEER_PENDING_LIMIT {
            enqueue(n).unwrap();
        }
        assert_eq!(
            enqueue(PEER_PENDING_LIMIT),
            Err(IntentServiceError::ResourceExhausted)
        );
        for _ in 0..PEER_PENDING_LIMIT {
            release.send(()).unwrap();
        }
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            let rows = service.observations(peer, &filter).unwrap();
            if let ObservationStatus::Complete { result, .. } = &rows[0].outcome {
                assert_eq!(result.label, Label::Aligned);
                break;
            }
            assert!(Instant::now() < deadline, "{rows:?}");
            std::thread::yield_now();
        }
    }
}
