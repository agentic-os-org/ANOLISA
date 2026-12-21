//! 拒绝审计绑定版本关联与有界分页；不以有限缓存伪装永久或完整历史。
use super::{CgroupProvider, CgroupRuntime, Record, failure};
use crate::cgroup_file_guard::KernelAuditEvent;
use agentsight_enforcement_protocol::{
    CgroupAuditEvent, CgroupAuditPage, CgroupBindingStatus, RemoteError,
};
use std::collections::{HashMap, VecDeque};
use uuid::Uuid;

const HISTORY_LIMIT: usize = 128;

struct Stored {
    sequence: u64,
    binding_id: Uuid,
    raw: KernelAuditEvent,
}

#[derive(Default)]
pub(super) struct AuditState {
    events: VecDeque<Stored>,
    sequence: u64,
    kernel_dropped: u64,
    malformed: u64,
    seen_malformed: u64,
    read_failed: bool,
}

impl AuditState {
    pub(super) fn ready(&self) -> bool {
        !self.read_failed && self.kernel_dropped == 0 && self.malformed == 0
    }

    pub(super) fn gap(&self) -> &'static str {
        if self.ready() {
            "audit_query_bounded"
        } else {
            "audit_unavailable"
        }
    }

    pub(super) fn annotate(&self, status: &mut CgroupBindingStatus) {
        status.audit_ready = self.ready();
        status
            .gaps
            .retain(|gap| gap != "audit_query_bounded" && gap != "audit_unavailable");
        status.gaps.push(self.gap().into());
    }

    fn add(&mut self, raw: KernelAuditEvent, records: &HashMap<Uuid, Record>) {
        let Some((id, _)) = records.iter().find(|(_, record)| {
            record.status.target.cgroup_id.get() == raw.cgroup_id
                && record.status.generation == raw.generation
                && record.transaction_id == raw.transaction_id
        }) else {
            self.malformed = self.malformed.saturating_add(1);
            return;
        };
        let Some(sequence) = self.sequence.checked_add(1) else {
            self.read_failed = true;
            return;
        };
        self.sequence = sequence;
        if self.events.len() == HISTORY_LIMIT {
            self.events.pop_front();
        }
        self.events.push_back(Stored {
            sequence,
            binding_id: *id,
            raw,
        });
    }

    fn page(
        &self,
        after: u64,
        limit: u32,
        records: &HashMap<Uuid, Record>,
    ) -> Result<CgroupAuditPage, RemoteError> {
        if after > self.sequence || !(1..=64).contains(&limit) {
            return Err(failure(
                "invalid_request",
                "audit cursor is ahead of received events or page limit invalid",
            ));
        }
        let oldest = self
            .events
            .front()
            .map_or(self.sequence.saturating_add(1), |event| event.sequence);
        let mut events = Vec::new();
        for event in self
            .events
            .iter()
            .filter(|event| event.sequence > after)
            .take(limit as usize)
        {
            let record = records
                .get(&event.binding_id)
                .ok_or_else(|| failure("internal_error", "audit version association missing"))?;
            let raw = &event.raw;
            events.push(CgroupAuditEvent {
                sequence: event.sequence,
                registration_id: record.status.target.registration_id,
                binding_id: event.binding_id,
                policy_id: record.status.policy_id.clone(),
                policy_revision: record.status.policy_revision.clone(),
                generation: raw.generation,
                timestamp_ns: raw.timestamp_ns.to_string(),
                cgroup_id: record.status.target.cgroup_id,
                inode: raw.inode.to_string(),
                device: raw.device,
                object_generation: raw.object_generation,
                kernel_pid: (raw.pid_tgid >> 32) as u32,
                kernel_tid: raw.pid_tgid as u32,
                operation: raw.operation,
                error: raw.error,
                parent_identity: raw.parent_identity,
            });
        }
        Ok(CgroupAuditPage {
            next_sequence: events.last().map_or(after, |event| event.sequence),
            events,
            oldest_sequence: oldest,
            history_lost: after.saturating_add(1) < oldest,
            kernel_dropped: self.kernel_dropped,
            malformed_events: self.malformed,
        })
    }
}

impl<P: CgroupProvider> CgroupRuntime<P> {
    pub(super) fn refresh_audit(&mut self) {
        match self.guard.drain_audit() {
            Ok(batch) => {
                self.audit.kernel_dropped = self.audit.kernel_dropped.max(batch.kernel_dropped);
                self.audit.malformed = self
                    .audit
                    .malformed
                    .saturating_add(batch.malformed.saturating_sub(self.audit.seen_malformed));
                self.audit.seen_malformed = self.audit.seen_malformed.max(batch.malformed);
                for event in batch.events {
                    self.audit.add(event, &self.records);
                }
            }
            Err(error) => {
                if !self.audit.read_failed {
                    log::warn!("cgroup audit read failed; file enforcement retained: {error}");
                    self.audit.malformed = self.audit.malformed.saturating_add(1);
                }
                self.audit.read_failed = true;
            }
        }
    }

    pub(super) fn audit_page(
        &self,
        after: u64,
        limit: u32,
    ) -> Result<CgroupAuditPage, RemoteError> {
        self.audit.page(after, limit, &self.records)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn rendering_audit_state_does_not_rewrite_cached_enforcement() {
        let record = super::super::tests::record();
        let original = record.status.clone();
        let mut status = original.clone();
        AuditState::default().annotate(&mut status);
        assert!(status.audit_ready);
        assert_eq!(status.gaps, vec!["audit_query_bounded"]);
        assert_eq!(record.status, original);
        let failed = AuditState {
            kernel_dropped: 1,
            ..Default::default()
        };
        failed.annotate(&mut status);
        assert!(!status.audit_ready);
        assert_eq!(status.gaps, vec!["audit_unavailable"]);
        assert!(status.policy_committed && status.coverage_ready);
    }
    #[test]
    fn empty_history_has_explicit_cursor_and_no_fake_event() {
        let audit = AuditState::default();
        let page = audit.page(0, 64, &HashMap::new()).unwrap();
        assert!(page.events.is_empty());
        assert_eq!(page.next_sequence, 0);
        assert_eq!(page.oldest_sequence, 1);
        assert!(!page.history_lost);
        assert!(audit.page(1, 64, &HashMap::new()).is_err());
    }
    #[test]
    fn old_version_events_keep_identity_and_eviction_is_visible() {
        let mut record = super::super::tests::record();
        record.transaction_id = Uuid::new_v4();
        record.status.state = agentsight_enforcement_protocol::CgroupBindingState::Superseded;
        let raw = KernelAuditEvent {
            timestamp_ns: 1,
            cgroup_id: record.status.target.cgroup_id.get(),
            inode: u64::MAX,
            pid_tgid: (42 << 32) | 43,
            transaction_id: record.transaction_id,
            domain: 1,
            generation: record.status.generation,
            device: 1,
            object_generation: 0,
            operation: 1,
            error: 1,
            parent_identity: false,
        };
        let id = record.status.binding_id;
        let records = HashMap::from([(id, record)]);
        let mut audit = AuditState::default();
        for _ in 0..130 {
            audit.add(raw.clone(), &records);
        }
        let page = audit.page(0, 2, &records).unwrap();
        assert!(page.history_lost);
        assert_eq!(page.oldest_sequence, 3);
        assert_eq!(page.next_sequence, 4);
        assert_eq!(page.events[0].binding_id, id);
        assert_eq!(page.events[0].inode, u64::MAX.to_string());
        let page = audit.page(128, 64, &records).unwrap();
        assert!(!page.history_lost);
        assert_eq!(page.events.len(), 2);
        assert!(audit.ready());
        let unknown = KernelAuditEvent {
            transaction_id: Uuid::new_v4(),
            ..raw
        };
        audit.add(unknown, &records);
        assert!(!audit.ready());
        assert_eq!(audit.page(130, 1, &records).unwrap().malformed_events, 1);
    }
    #[test]
    fn losses_are_sticky_and_not_confused_with_history_retention() {
        let mut audit = AuditState::default();
        assert!(audit.ready());
        audit.kernel_dropped = 1;
        assert!(!audit.ready());
        assert_eq!(audit.page(0, 1, &HashMap::new()).unwrap().kernel_dropped, 1);
    }
}
