//! Best-effort acknowledgement of a retired approval, independent of the cancelled event.

use crate::{check, encode, Error, Failure, Host};
use aw_provider::{ReleaseOutcome, VERSION};
use serde_json::json;
use std::{
    io::Read,
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

/// Maximum time for a release exchange, excluding bounded process-group cleanup.
pub const RELEASE_TIMEOUT: Duration = Duration::from_millis(250);

/// Correlation for the Provider invocation that opened a single approval.
pub struct ApprovalRelease {
    /// Configured Provider on the original Host.
    pub provider: String,
    /// Request ID of the invoke exchange that returned ask.
    pub invoke_request_id: String,
    /// Step that requested approval.
    pub step_id: String,
    /// Service event that held this approval.
    pub event_id: String,
    /// Single-use approval identifier.
    pub approval_id: String,
}

// A reservation store can outlive the Host or span PID namespaces. Scope
// the local sequence to the discovery that enabled release notifications.
pub(super) struct Generation(u128);

impl Generation {
    pub(super) fn new() -> Result<Self, Error> {
        let mut entropy = [0; 16];
        std::fs::File::open("/dev/urandom")
            .and_then(|mut file| file.read_exact(&mut entropy))
            .map_err(|_| Error::Invalid("approval generation unavailable"))?;
        Ok(Self(u128::from_be_bytes(entropy)))
    }

    pub(super) fn invoke_id(&self, local_id: &str) -> String {
        format!("{:032x}-{local_id}", self.0)
    }
}

impl Host {
    pub(super) fn release_generation(&self, provider: &str) -> Option<&Generation> {
        self.providers.get(provider)?.release_generation.as_ref()
    }

    /// Check the discovery evidence retained by this exact policy snapshot.
    pub fn accepts_approval_release(&self, provider: &str) -> bool {
        self.release_generation(provider).is_some()
    }

    /// Send a cleanup-only request to an opted-in Provider. Other Providers are skipped.
    /// The caller supplies an independent cleanup deadline after retiring the event.
    ///
    /// # Errors
    /// Returns transport or acknowledgement failures. A cleanup error prevents
    /// the Service from confirming instance release.
    pub fn notify_approval_release(
        &self,
        release: &ApprovalRelease,
        outcome: ReleaseOutcome,
        deadline: Instant,
    ) -> Result<(), Failure> {
        if !self.accepts_approval_release(&release.provider) {
            return Ok(());
        }
        let provider = self
            .providers
            .get(&release.provider)
            .ok_or(aw_provider::Error::Invalid("missing release Provider"))?;
        let deadline = deadline.min(Instant::now() + RELEASE_TIMEOUT.min(provider.timeout));
        let cancelled = AtomicBool::new(false);
        check(deadline, &cancelled)?;
        let input = encode(&json!({
            "api_version": VERSION, "method": "approval_release",
            "request_id": crate::identifier().map_err(|_| aw_provider::Error::Invalid("release ID exhausted"))?,
            "invoke_request_id": release.invoke_request_id, "approval_id": release.approval_id,
            "event_id": release.event_id, "step_id": release.step_id,
            "outcome": outcome, "config": provider.config,
        }))?;
        let request = self.protocol.parse_request(&input)?;
        let output = aw_exec::run_cooperative(
            &provider.command,
            &input,
            provider.limits,
            deadline,
            &cancelled,
        )?;
        if !output.status.success() {
            return Err(Failure::Exit);
        }
        if output.input_bytes_written != input.len() {
            return Err(Failure::IncompleteInput);
        }
        self.protocol.check_response(&request, &output.stdout)?;
        check(deadline, &cancelled)?;
        Ok(())
    }
}

#[cfg(test)]
mod tests {
    use super::Generation;
    use std::collections::BTreeMap;

    #[test]
    fn delayed_release_cannot_match_a_reused_local_identifier() {
        let first = Generation::new().unwrap().invoke_id("aw-1-7");
        let later = Generation::new().unwrap().invoke_id("aw-1-7");
        assert_ne!(first, later);
        let mut reservations = BTreeMap::from([(first.clone(), "old"), (later.clone(), "new")]);
        assert_eq!(reservations.remove(&first), Some("old"));
        assert_eq!(reservations.remove(&first), None);
        assert_eq!(reservations.get(&later), Some(&"new"));
    }
}
