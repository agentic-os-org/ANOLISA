//! 会话拒绝的稳定身份关联与有界分页，不用最新版本覆盖内核事件。
use super::{SessionController, SessionKernel, failure};
use agentsight_enforcement_protocol::{RemoteError, SessionAuditEvent, SessionAuditPage};
use std::collections::VecDeque;

#[derive(Default)]
pub(super) struct AuditState {
    events: VecDeque<SessionAuditEvent>,
    sequence: u64,
    kernel_errors: u64,
    read_errors: u64,
}
impl AuditState {
    pub(super) fn page(&self, after: u64, limit: u32) -> Result<SessionAuditPage, RemoteError> {
        if after > self.sequence || !(1..=64).contains(&limit) {
            return Err(failure(
                "invalid_request",
                "session audit cursor or page limit invalid",
            ));
        }
        let oldest = self
            .events
            .front()
            .map_or(self.sequence.saturating_add(1), |event| event.sequence);
        let events: Vec<_> = self
            .events
            .iter()
            .filter(|event| event.sequence > after)
            .take(limit as usize)
            .cloned()
            .collect();
        Ok(SessionAuditPage {
            next_sequence: events.last().map_or(after, |event| event.sequence),
            oldest_sequence: oldest,
            history_lost: after.saturating_add(1) < oldest,
            events,
            kernel_errors: self.kernel_errors,
            read_errors: self.read_errors,
            audit_ready: self.kernel_errors == 0 && self.read_errors == 0,
        })
    }
}
impl<K: SessionKernel> SessionController<K> {
    pub(super) fn refresh_audit(&mut self) {
        match self.kernel.audit_error_count() {
            Ok(errors) => self.audit.kernel_errors = self.audit.kernel_errors.max(errors),
            Err(_) => self.audit.read_errors = self.audit.read_errors.saturating_add(1),
        }
        let events = match self.kernel.take_audit() {
            Ok(events) => events,
            Err(error) => {
                if self.audit.read_errors == 0 {
                    log::warn!(
                        "session audit unavailable: {}: {}; enforcement retained",
                        error.code,
                        error.message
                    );
                }
                self.audit.read_errors = self.audit.read_errors.saturating_add(1);
                return;
            }
        };
        if events.len() > 128 {
            self.audit.read_errors = self.audit.read_errors.saturating_add(1);
            return;
        }
        for mut event in events {
            let Some(sequence) = self.audit.sequence.checked_add(1) else {
                self.audit.read_errors = self.audit.read_errors.saturating_add(1);
                return;
            };
            // 同一授权的业务身份稳定；事件 security_version 保留旧值，绝不改成最新版本。
            let record = self.records.values().find(|record| {
                Some(record.status.request.registration_id) == event.registration_id
                    && record.status.request.session_key.digest().ok()
                        == Some(event.identity_digest)
            });
            if let Some(record) = record {
                event.authorization_id = Some(record.status.request.authorization_id);
                event.session_key = Some(record.status.request.session_key.clone());
            }
            self.audit.sequence = sequence;
            event.sequence = sequence;
            if self.audit.events.len() == 128 {
                self.audit.events.pop_front();
            }
            self.audit.events.push_back(event);
        }
    }
}
