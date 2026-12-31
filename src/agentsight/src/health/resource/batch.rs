//! Commit resource records before scheduling any attached diagnosis.

use std::time::{Duration, Instant};

use super::rollup::Observation;
use super::{GenAISqliteStore, ResourceSample};

const FLUSH_INTERVAL: Duration = Duration::from_secs(5);
pub(crate) const MAX_PENDING_ROWS: usize = 1024;

/// Bounded retry queue shared by native samplers.
pub(crate) struct ResourceBatch {
    /// Records awaiting an atomic commit.
    pub(crate) rows: Vec<Observation>,
    /// Monotonic deadline baseline for partial batches.
    pub(crate) last_flush: Instant,
}

impl ResourceBatch {
    /// Start an empty commit interval.
    pub(crate) fn new() -> Self {
        Self {
            rows: Vec::new(),
            last_flush: Instant::now(),
        }
    }

    /// Commit on an event, size bound or elapsed interval.
    pub(crate) fn due(&self, now: Instant) -> bool {
        !self.rows.is_empty()
            && (now.duration_since(self.last_flush) >= FLUSH_INTERVAL
                || self.rows.len() >= MAX_PENDING_ROWS
                || self.rows.iter().any(|(_, detail)| detail.finding.is_some()))
    }

    /// Schedule a pending diagnosis only after its evidence commits.
    pub(crate) fn flush(
        &mut self,
        store: &GenAISqliteStore,
        mut schedule: impl FnMut(&ResourceSample, &serde_json::Value),
    ) {
        let rows = self
            .rows
            .iter()
            .map(|(sample, detail)| (sample, Some(detail)));
        if let Err(error) = store.insert_resource_batch(rows) {
            log::warn!(
                "Failed to persist {} resource samples: {error}",
                self.rows.len()
            );
            // Retry on the next tick, but bound retained data during a prolonged outage.
            if self.rows.len() > MAX_PENDING_ROWS {
                let excess = self.rows.len() - MAX_PENDING_ROWS;
                log::warn!("Resource backlog full, dropping {excess} samples");
                let mut to_drop = excess;
                self.rows.retain(|(_, detail)| {
                    if to_drop > 0 && detail.finding.is_none() {
                        to_drop -= 1;
                        return false;
                    }
                    true
                });
                self.rows.drain(..to_drop);
            }
            return;
        }
        self.last_flush = Instant::now();
        // Even an immediate attach failure must find the committed pending observation.
        for (sample, detail) in self.rows.drain(..) {
            if let Some(finding) = detail.finding
                && finding.get("file_diagnosis").is_some()
            {
                schedule(&sample, &finding);
            }
        }
    }
}

/// Only a live target sampled on this tick can authorize a probe. Preserve simultaneous
/// rule transitions and share their single pending observation and concurrency limits.
pub(crate) fn apply_requests(samples: &mut [Observation], requests: Vec<(i32, u64, i64)>) {
    for (pid, start, requested) in requests {
        let Some((_, detail)) = samples
            .iter_mut()
            .find(|(sample, detail)| sample.pid == pid && detail.process_start_ticks == start)
        else {
            continue;
        };
        let finding = detail.finding.get_or_insert_with(|| {
            serde_json::json!({
                "process_start_ticks":start, "events":[]
            })
        });
        if let Some(events) = finding["events"].as_array_mut() {
            events.push(
                serde_json::json!({"kind":"manual_file_diagnosis","state":"triggered",
                "request_id":requested.to_string()}),
            );
            finding["file_diagnosis"] = serde_json::json!({"status":"pending"});
        }
    }
}
