//! Applies daemon execution limits to the shared intent drift check.

use std::time::Instant;

use asc_intent::drift::{DriftError, DriftResult, DriftState};
use asc_model_client::provider::ProviderError;

use super::{IntentService, IntentServiceError};
use crate::PeerCredentials;

pub(super) const MODEL: &str = "deepseek-v4.1-flash";

impl IntentService {
    /// Checks intent drift within the peer's execution limit and request deadline.
    ///
    /// # Errors
    /// Returns an error for invalid or oversized state, unavailable transport, execution limits,
    /// cancellation or an expired deadline. Unsupported judgments return an uncertain result.
    pub fn check_drift(
        &self,
        peer: PeerCredentials,
        state: &DriftState,
        deadline: Instant,
        cancelled: impl Fn() -> bool,
    ) -> Result<DriftResult, IntentServiceError> {
        let check = || {
            if Instant::now() >= deadline || cancelled() {
                Err(IntentServiceError::DeadlineExceeded)
            } else {
                Ok(())
            }
        };
        check()?;
        let drift = state.prepare().map_err(|error| drift_error(&error))?;
        let _permit = self.acquire(peer.uid())?;
        check()?;
        let result = drift.check(self.provider.as_ref(), MODEL, deadline);
        check()?;
        result.map_err(|error| drift_error(&error))
    }
}

pub(super) fn drift_error(error: &DriftError) -> IntentServiceError {
    match error {
        DriftError::InvalidState => IntentServiceError::InvalidArgument,
        DriftError::StateTooLarge => IntentServiceError::ResourceExhausted,
        DriftError::Encoding => IntentServiceError::Internal,
        DriftError::Provider(ProviderError::DeadlineExceeded) => {
            IntentServiceError::DeadlineExceeded
        }
        DriftError::Provider(_) => IntentServiceError::Unavailable,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use asc_intent::drift::Label;
    use asc_model_client::provider::ModelProvider;
    use serde_json::json;
    use std::sync::Arc;
    use std::time::Duration;

    struct FailedModel(fn() -> ProviderError);

    impl ModelProvider for FailedModel {
        fn complete(&self, _: &str, _: &str, _: &str, _: Instant) -> Result<String, ProviderError> {
            Err((self.0)())
        }
    }

    #[test]
    fn distinguishes_expiry_invalid_output_and_unavailable_transport() {
        let state: DriftState = serde_json::from_value(json!({
            "task": {"goal": "Diagnose the failure.", "deliverable": "A report."},
            "action": {"operation": "read_file", "arguments": {"path": "build/linker.log"}},
        }))
        .unwrap();
        let peer = PeerCredentials::new(1000, 1000, 1);
        let service = IntentService::new(
            Arc::new(FailedModel(|| ProviderError::InvalidResponse)),
            "fixture".into(),
            || 0,
        );
        assert_eq!(
            service
                .check_drift(peer, &state, Instant::now(), || false)
                .unwrap_err(),
            IntentServiceError::DeadlineExceeded
        );
        let deadline = Instant::now() + Duration::from_secs(5);
        let result = service
            .check_drift(peer, &state, deadline, || false)
            .unwrap();
        assert_eq!(result.label, Label::Uncertain);
        assert!(result.evidence.is_none());
        let unavailable = IntentService::new(
            Arc::new(FailedModel(|| ProviderError::Transport)),
            "fixture".into(),
            || 0,
        );
        assert_eq!(
            unavailable
                .check_drift(peer, &state, deadline, || false)
                .unwrap_err(),
            IntentServiceError::Unavailable
        );
    }
}
