//! Recover receipts when a one-time shell launcher exits before reporting its result.

use std::fs::File;
use std::os::unix::fs::FileExt as _;

use super::{AuthorizationError, AuthorizationService, PendingDecision, host_finished_event};
use crate::PeerCredentials;
use asc_security_events::SecurityEvent;

pub(super) struct ShellExecutor {
    peer: PeerCredentials,
    // Holding the procfs file pins the task identity across numeric PID reuse.
    stat: File,
}

impl ShellExecutor {
    pub(super) fn pin(peer: PeerCredentials) -> Result<Self, AuthorizationError> {
        let stat = File::open(format!("/proc/{}/stat", peer.pid()))
            .map_err(|_| AuthorizationError::Unavailable)?;
        Ok(Self { peer, stat })
    }

    fn exited(&self) -> Result<bool, AuthorizationError> {
        // Field 2 is parenthesized and can itself contain spaces and closing parentheses.
        let mut bytes = [0; 512];
        match self.stat.read_at(&mut bytes, 0) {
            Ok(n) => {
                let line = &bytes[..n];
                let state = line
                    .iter()
                    .rposition(|&b| b == b')')
                    .and_then(|end| line.get(end + 2))
                    .ok_or(AuthorizationError::Internal)?;
                Ok(matches!(state, b'Z' | b'X' | b'x'))
            }
            Err(error) if error.raw_os_error() == Some(rustix::io::Errno::SRCH.raw_os_error()) => {
                Ok(true)
            }
            Err(_) => Err(AuthorizationError::Unavailable),
        }
    }
}

impl PendingDecision {
    fn take_shell_receipt(
        &mut self,
        now: u64,
    ) -> Result<Option<SecurityEvent>, AuthorizationError> {
        if !self.request.context.shell_handoff || self.reporting {
            return Ok(None);
        }
        let event = if let Some(event) = self.failed_receipt.take() {
            event
        } else {
            let Some(executor) = &self.shell_executor else {
                return Ok(None);
            };
            if !executor.exited()? {
                return Ok(None);
            }
            host_finished_event(executor.peer, &self.decision, now, true)?
        };
        self.reporting = true;
        self.shell_executor = None;
        Ok(Some(event))
    }
}

impl AuthorizationService {
    /// Expires unclaimed shell decisions, records launcher exits and retries saved receipts.
    ///
    /// # Errors
    /// Returns a process observation or storage error after servicing the other handoffs.
    pub fn reap_shell_receipts(&self, now: u64) -> Result<(), AuthorizationError> {
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let mut receipts = Vec::new();
        let mut result = Ok(());
        pending.retain(|id, item| {
            if item.unclaimed_expired(now) {
                return false;
            }
            match item.take_shell_receipt(now) {
                Ok(Some(event)) => receipts.push((id.clone(), event)),
                Ok(None) => {}
                Err(error) => result = Err(error),
            }
            true
        });
        drop(pending);
        for (id, event) in receipts {
            if let Err(error) = self.record_terminal(&id, event) {
                result = Err(error);
            }
        }
        result
    }
}
