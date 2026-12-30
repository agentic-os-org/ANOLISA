//! Unapproved proposals and advisory reviews from authenticated peers within bounded input budgets.

mod drift;
mod observations;
mod trajectory;

use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

pub use asc_intent::{CommandInput, CommandPolicyOutcome};
use asc_intent::{
    IntentError, PolicyError, ProposalContext, ProposalError, ProposalOutcome, TaskInput,
};
use asc_model_client::provider::{ModelProvider, ProviderError};
use sha2::{Digest as _, Sha256};

use crate::PeerCredentials;

/// Proposal failure categories without sensitive input.
#[derive(Debug, Clone, Copy, PartialEq, Eq, thiserror::Error)]
pub enum IntentServiceError {
    /// Invalid task, lifetime or materials.
    #[error("invalid intent input")]
    InvalidArgument,
    /// An input, output or background queue limit was exceeded.
    #[error("intent capacity exhausted")]
    ResourceExhausted,
    /// Configuration is unavailable or the model returned no valid intent.
    #[error("intent service unavailable")]
    Unavailable,
    /// Cancellation, model deadline or candidate expiry.
    #[error("intent deadline exceeded")]
    DeadlineExceeded,
    /// Internal encoding or Cedar validation failed.
    #[error("intent compilation failed")]
    Internal,
}

/// Initial proposal input without caller-supplied identity or digests.
pub struct IntentInput {
    /// Original task text.
    pub task: String,
    /// Requested lifetime in seconds.
    pub ttl: u32,
    /// Optional agent category to embed in the generated policy.
    pub agent_type: Option<String>,
}

/// Initial proposal use case shared by the daemon composition root.
/// Candidates and approval records are never persisted.
pub struct IntentService {
    provider: Arc<dyn ModelProvider>,
    model: String,
    clock: Arc<dyn Fn() -> i64 + Send + Sync>,
    observer: Mutex<Option<observations::Observer>>,
    trajectory: Arc<Mutex<trajectory::Journal>>,
}

impl IntentService {
    /// Injects the configured model and trusted Unix-seconds clock without calling the model.
    pub fn new(
        provider: Arc<dyn ModelProvider>,
        model: String,
        clock: impl Fn() -> i64 + Send + Sync + 'static,
    ) -> Self {
        Self {
            provider,
            model,
            clock: Arc::new(clock),
            observer: Mutex::new(None),
            trajectory: Arc::default(),
        }
    }

    /// Generates a candidate without approval or authorization.
    ///
    /// `request_id` must be server-generated and `peer` must come from authenticated transport.
    /// The cancellation callback reads live control state even after model dispatch.
    ///
    /// # Errors
    /// Returns no candidate on invalid input, exhausted limits, cancellation, expiry,
    /// model failure or compilation failure.
    pub fn propose(
        &self,
        peer: PeerCredentials,
        request_id: &str,
        input: IntentInput,
        deadline: Instant,
        cancelled: impl Fn() -> bool,
    ) -> Result<ProposalOutcome, IntentServiceError> {
        let check = || {
            if Instant::now() >= deadline || cancelled() {
                Err(IntentServiceError::DeadlineExceeded)
            } else {
                Ok(())
            }
        };
        check()?;
        let created_at = (self.clock)();
        if input.task.len() > 64 * 1024 {
            return Err(IntentServiceError::ResourceExhausted);
        }
        if input.task.trim().is_empty() || !(1..=1800).contains(&input.ttl) {
            return Err(IntentServiceError::InvalidArgument);
        }
        if let Some(name) = input.agent_type.as_deref() {
            asc_intent::validate_task_agent_type(name)
                .map_err(|_| IntentServiceError::InvalidArgument)?;
        }
        if self.model.trim().is_empty()
            || self.model.len() > 256
            || self.model.chars().any(char::is_control)
        {
            return Err(IntentServiceError::Unavailable);
        }
        let expires_at = created_at
            .checked_add(i64::from(input.ttl))
            .ok_or(IntentServiceError::Internal)?;
        let task_id = format!(
            "intent-{}-{:x}",
            peer.uid(),
            Sha256::digest(request_id.as_bytes())
        );
        let context = ProposalContext::new(task_id.clone(), created_at, input.ttl)
            .map_err(|_| IntentServiceError::Internal)?;
        let task = TaskInput {
            source_id: format!("source-{task_id}"),
            text: input.task,
        };
        check()?;
        let remaining = expires_at
            .checked_sub((self.clock)())
            .filter(|seconds| *seconds > 0)
            .ok_or(IntentServiceError::DeadlineExceeded)?;
        let model_deadline = deadline.min(Instant::now() + Duration::from_secs(30)).min(
            Instant::now()
                + Duration::from_secs(
                    u64::try_from(remaining).map_err(|_| IntentServiceError::DeadlineExceeded)?,
                ),
        );
        let result = asc_intent::propose_task_for_agent(
            self.provider.as_ref(),
            &self.model,
            &task,
            &context,
            model_deadline,
            input.agent_type.as_deref(),
        );
        check()?;
        if (self.clock)() >= expires_at {
            return Err(IntentServiceError::DeadlineExceeded);
        }
        let outcome = result.map_err(|error| {
            let reason = match &error {
                ProposalError::Intent(IntentError::InvalidDraft) => "invalid_draft_fields",
                ProposalError::Intent(IntentError::Provider(_)) => "provider_failure",
                ProposalError::Policy(_) => "cedar_validation",
                _ => "input_or_deadline",
            };
            tracing::warn!(target: "asc_process_diagnostic", reason, "intent proposal failed");
            proposal_error(&error)
        })?;
        let bytes = serde_json::to_vec(&outcome).map_err(|_| IntentServiceError::Internal)?;
        if bytes.len() > asc_intent::MAX_CANDIDATE_BYTES {
            return Err(IntentServiceError::ResourceExhausted);
        }
        check()?;
        if (self.clock)() >= expires_at {
            return Err(IntentServiceError::DeadlineExceeded);
        }
        Ok(outcome)
    }

    /// Proposes Cedar for one command.
    ///
    /// The peer must come from an authenticated transport; no PAP read, PDP call, execution or
    /// persisted policy. Results are dropped on cancellation or timeout.
    ///
    /// # Errors
    /// Invalid input, exhausted limits, service failures, cancellation and timeouts all return no
    /// candidate.
    pub fn propose_command(
        &self,
        _peer: PeerCredentials,
        input: &CommandInput,
        deadline: Instant,
        cancelled: impl Fn() -> bool,
    ) -> Result<CommandPolicyOutcome, IntentServiceError> {
        let check = || {
            if Instant::now() >= deadline || cancelled() {
                Err(IntentServiceError::DeadlineExceeded)
            } else {
                Ok(())
            }
        };
        check()?;
        if input.command.len() > asc_intent::MAX_COMMAND_BYTES
            || input.cwd.len() > asc_intent::MAX_CWD_BYTES
        {
            return Err(IntentServiceError::ResourceExhausted);
        }
        input
            .validate()
            .map_err(|_| IntentServiceError::InvalidArgument)?;
        if self.model.trim().is_empty()
            || self.model.len() > 256
            || self.model.chars().any(char::is_control)
        {
            return Err(IntentServiceError::Unavailable);
        }
        check()?;
        let result =
            asc_intent::propose_command(self.provider.as_ref(), &self.model, input, deadline);
        check()?;
        result.map_err(|error| proposal_error(&error))
    }

    /// Independent review uses the same provider as proposals.
    pub(crate) fn review(&self, system: &str, input: &str, deadline: Instant) -> Option<String> {
        self.provider
            .complete(&self.model, system, input, deadline)
            .ok()
    }

    /// Extract untrusted task fields under the authenticated request's deadline.
    ///
    /// # Errors
    /// Rejects invalid input, model failures, cancellation and late results.
    pub fn extract(
        &self,
        _peer: PeerCredentials,
        task: &str,
        deadline: Instant,
        cancelled: impl Fn() -> bool,
    ) -> Result<asc_intent::requirements::Suggestions, IntentServiceError> {
        use asc_daemon_protocol::intent::INTENT_TASK_BYTES;
        if task.len() > INTENT_TASK_BYTES {
            return Err(IntentServiceError::ResourceExhausted);
        }
        if task.trim().is_empty() || task.contains('\0') {
            return Err(IntentServiceError::InvalidArgument);
        }
        let deadline = deadline.min(Instant::now() + asc_intent::INTENT_BUDGET);
        if cancelled() || Instant::now() >= deadline {
            return Err(IntentServiceError::DeadlineExceeded);
        }
        let response =
            asc_intent::requirements::extract(self.provider.as_ref(), &self.model, task, deadline);
        if cancelled() || Instant::now() >= deadline {
            return Err(IntentServiceError::DeadlineExceeded);
        }
        response.map_err(|e| proposal_error(&ProposalError::Intent(e)))
    }
}

fn proposal_error(error: &ProposalError) -> IntentServiceError {
    match error {
        ProposalError::DeadlineExceeded
        | ProposalError::Intent(
            IntentError::DeadlineExceeded | IntentError::Provider(ProviderError::DeadlineExceeded),
        ) => IntentServiceError::DeadlineExceeded,
        ProposalError::Intent(IntentError::InvalidInput) => IntentServiceError::InvalidArgument,
        // The model answered past its content budget; that is an exhausted budget, not a missing
        // or broken service.
        ProposalError::Intent(IntentError::Provider(ProviderError::ResponseTooLarge)) => {
            IntentServiceError::ResourceExhausted
        }
        ProposalError::Intent(_) => IntentServiceError::Unavailable,
        ProposalError::Policy(PolicyError::TooLarge) => IntentServiceError::ResourceExhausted,
        ProposalError::InvalidContext | ProposalError::Policy(_) => IntentServiceError::Internal,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asc_model_client::provider::FakeProvider;

    fn service() -> IntentService {
        IntentService::new(
            Arc::new(FakeProvider::new("{}".into())),
            "fixture".into(),
            || 2_000_000_000,
        )
    }

    fn input(ttl: u32) -> IntentInput {
        IntentInput {
            agent_type: None,
            task: "Read /work/report.csv".into(),
            ttl,
        }
    }

    struct Blocked {
        entered: std::sync::mpsc::Sender<()>,
        release: Arc<(Mutex<bool>, std::sync::Condvar)>,
    }
    impl ModelProvider for Blocked {
        fn complete(&self, _: &str, _: &str, _: &str, _: Instant) -> Result<String, ProviderError> {
            self.entered.send(()).unwrap();
            let (lock, wake) = &*self.release;
            let (released, _) = wake
                .wait_timeout_while(lock.lock().unwrap(), Duration::from_secs(5), |released| {
                    !*released
                })
                .unwrap();
            assert!(*released, "blocked fixture watchdog");
            Err(ProviderError::Transport)
        }
    }

    #[test]
    fn same_uid_overlaps_beyond_four_calls_and_discards_cancelled_results() {
        let (entered, started) = std::sync::mpsc::channel();
        let release = Arc::new((Mutex::new(false), std::sync::Condvar::new()));
        let cancelled = std::sync::atomic::AtomicBool::new(false);
        let service = IntentService::new(
            Arc::new(Blocked {
                entered,
                release: Arc::clone(&release),
            }),
            "fixture".into(),
            || 2_000_000_000,
        );
        std::thread::scope(|threads| {
            let jobs: Vec<_> = (1..=12)
                .map(|pid| {
                    let service = &service;
                    let cancelled = &cancelled;
                    threads.spawn(move || {
                        let peer = PeerCredentials::new(0, 0, pid);
                        let deadline = Instant::now() + Duration::from_secs(5);
                        let stopped = || cancelled.load(std::sync::atomic::Ordering::Relaxed);
                        if pid % 2 == 0 {
                            service
                                .extract(peer, "Read logs", deadline, stopped)
                                .map(|_| ())
                        } else {
                            service
                                .propose(
                                    peer,
                                    &format!("blocked-{pid}"),
                                    input(60),
                                    deadline,
                                    stopped,
                                )
                                .map(|_| ())
                        }
                    })
                })
                .collect();
            // Every call must reach the provider before any call can return.
            let all_started = jobs
                .iter()
                .all(|_| started.recv_timeout(Duration::from_secs(2)).is_ok());
            cancelled.store(true, std::sync::atomic::Ordering::Relaxed);
            *release.0.lock().unwrap() = true;
            release.1.notify_all();
            assert!(all_started, "a concurrent request never reached the model");
            for job in jobs {
                assert!(matches!(
                    job.join().unwrap(),
                    Err(IntentServiceError::DeadlineExceeded)
                ));
            }
        });
    }

    #[test]
    fn invalid_input_expiry_and_provider_errors_return_no_candidate() {
        let service = service();
        for ttl in [0, 1801] {
            assert!(matches!(
                service.propose(
                    PeerCredentials::new(0, 0, 1),
                    "r",
                    input(ttl),
                    Instant::now() + Duration::from_secs(1),
                    || false
                ),
                Err(IntentServiceError::InvalidArgument)
            ));
        }
        assert!(matches!(
            service.propose(
                PeerCredentials::new(0, 0, 1),
                "r",
                input(1),
                Instant::now(),
                || false
            ),
            Err(IntentServiceError::DeadlineExceeded)
        ));
        assert!(matches!(
            service.propose(
                PeerCredentials::new(0, 0, 1),
                "r",
                input(1),
                Instant::now() + Duration::from_secs(1),
                || false
            ),
            Err(IntentServiceError::Unavailable)
        ));
        assert_eq!(
            proposal_error(&ProposalError::Policy(PolicyError::TooLarge)),
            IntentServiceError::ResourceExhausted
        );
        assert_eq!(
            proposal_error(&ProposalError::Intent(IntentError::Provider(
                ProviderError::ResponseTooLarge
            ))),
            IntentServiceError::ResourceExhausted
        );
        let clock = std::sync::atomic::AtomicI64::new(2_000_000_000);
        let expiring = IntentService::new(
            Arc::new(FakeProvider::new("{}".into())),
            "fixture".into(),
            move || clock.fetch_add(1, std::sync::atomic::Ordering::Relaxed),
        );
        assert!(matches!(
            expiring.propose(
                PeerCredentials::new(0, 0, 1),
                "r",
                input(1),
                Instant::now() + Duration::from_secs(5),
                || false
            ),
            Err(IntentServiceError::DeadlineExceeded)
        ));
    }

    #[derive(Default)]
    struct ReadReply(std::sync::atomic::AtomicUsize);
    impl ModelProvider for ReadReply {
        fn complete(
            &self,
            _: &str,
            _: &str,
            input: &str,
            _: Instant,
        ) -> Result<String, ProviderError> {
            use serde_json::json;
            self.0.fetch_add(1, std::sync::atomic::Ordering::Relaxed);
            let input: serde_json::Value = serde_json::from_str(input).unwrap();
            assert_eq!(input["task"]["text"], "[L1] Read /work/report.csv");
            assert!(input.get("paths").is_none());
            let policy = "permit(principal, action == SecCore::Action::\"file.read\", resource is SecCore::File) when { resource.path == \"/work/report.csv\" };";
            Ok(json!({"policy":policy,"unresolved":[]}).to_string())
        }
    }

    #[test]
    fn completed_candidates_are_discarded_when_expired_before_return() {
        use std::sync::atomic::{AtomicUsize, Ordering};
        for expire_on in [None, Some(2), Some(3)] {
            let provider = Arc::new(ReadReply::default());
            let reads = AtomicUsize::new(0);
            let service = IntentService::new(provider.clone(), "fixture".into(), move || {
                let read = reads.fetch_add(1, Ordering::Relaxed);
                2_000_000_000 + i64::from(expire_on.is_some_and(|limit| read >= limit))
            });
            let input = input(1);
            let result = service.propose(
                PeerCredentials::new(0, 0, 1),
                "expiry",
                input,
                Instant::now() + Duration::from_secs(5),
                || false,
            );
            if expire_on.is_none() {
                assert!(matches!(result, Ok(ProposalOutcome::Candidate { .. })));
            } else {
                assert!(matches!(result, Err(IntentServiceError::DeadlineExceeded)));
            }
            assert_eq!(provider.0.load(Ordering::Relaxed), 1);
        }
    }
}
