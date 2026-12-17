//! Recover receipts when a one-time shell launcher exits before reporting its result.

use std::fs::File;
use std::os::fd::OwnedFd;
use std::os::unix::fs::FileExt as _;
use std::sync::Arc;

use rustix::event::{PollFd, PollFlags, Timespec, poll};

use super::{
    AuthorizationError, AuthorizationService, DecisionVerdict, PendingDecision, host_finished_event,
};
use crate::PeerCredentials;
use asc_security_events::SecurityEvent;

pub(super) struct ShellExecutor {
    peer: PeerCredentials,
    process: ShellProcess,
}

enum ShellProcess {
    PidFd(Arc<OwnedFd>),
    // Keeping the opened stat file pins its task identity on older kernels.
    ProcStat(File),
}

impl ShellExecutor {
    pub(super) fn pin(
        peer: PeerCredentials,
        pidfd: Option<Arc<OwnedFd>>,
    ) -> Result<Self, AuthorizationError> {
        let process = match pidfd {
            Some(fd) => ShellProcess::PidFd(fd),
            None => ShellProcess::ProcStat(
                File::open(format!("/proc/{}/stat", peer.pid()))
                    .map_err(|_| AuthorizationError::Unavailable)?,
            ),
        };
        Ok(Self { peer, process })
    }

    fn exited(&self) -> Result<bool, AuthorizationError> {
        match &self.process {
            ShellProcess::PidFd(fd) => {
                let mut fds = [PollFd::new(fd.as_ref(), PollFlags::IN)];
                let no_wait = Timespec {
                    tv_sec: 0,
                    tv_nsec: 0,
                };
                poll(&mut fds, Some(&no_wait)).map_err(|_| AuthorizationError::Unavailable)?;
                let events = fds[0].revents();
                if events.intersects(PollFlags::ERR | PollFlags::NVAL) {
                    return Err(AuthorizationError::Unavailable);
                }
                Ok(events.intersects(PollFlags::IN | PollFlags::HUP))
            }
            ShellProcess::ProcStat(stat) => proc_stat_exited(stat),
        }
    }
}

fn proc_stat_exited(stat: &File) -> Result<bool, AuthorizationError> {
    // Field 2 is parenthesized and can itself contain spaces and closing parentheses.
    let mut bytes = [0; 512];
    match stat.read_at(&mut bytes, 0) {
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
            host_finished_event(executor.peer, self, now)?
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
        self.tasks.expire();
        let mut pending = self
            .pending
            .lock()
            .map_err(|_| AuthorizationError::Internal)?;
        let mut receipts = Vec::new();
        let mut result = Ok(());
        pending.retain(|id, item| {
            if item.unclaimed_expired(now) {
                if item.accepted_at.is_some() && item.decision.verdict == DecisionVerdict::StepUp {
                    match item.finish_event(item.peer, now) {
                        Ok(event) => receipts.push((id.clone(), event)),
                        Err(error) => result = Err(error),
                    }
                    return true;
                }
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
