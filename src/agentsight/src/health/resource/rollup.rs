//! Compact normal samples by UTC minute, keeping a bounded lead-in to each transition.
use std::collections::{HashMap, VecDeque};

use super::{ResourceDetails, ResourceSample};

/// Process measurements paired with their generation and optional event evidence.
pub(crate) type Observation = (ResourceSample, ResourceDetails);
const SECOND: i64 = 1_000_000_000;
const CONTEXT: i64 = 30 * SECOND;
const MINUTE: i64 = 60 * SECOND;

// Once a point leaves the pre-alert window it can only contribute to a mean.
// Retain the newest identity and timestamp, including any agent name change.
struct Minute {
    first: i64,
    count: u32,
    cpu: f64,
    rss: i128,
    writes: Option<u128>,
    latest: Observation,
}

#[derive(Default)]
struct History {
    recent: VecDeque<Observation>,
    minute: Option<Minute>,
    seen: bool,
    last: Option<i64>,
    detail_until: i64,
}

impl History {
    fn emit_minute(&mut self, out: &mut Vec<Observation>) {
        let Some(minute) = self.minute.take() else {
            return;
        };
        let (mut sample, mut detail) = minute.latest;
        sample.cpu_percent = minute.cpu / f64::from(minute.count);
        sample.memory_bytes = (minute.rss / i128::from(minute.count)) as i64;
        detail.write_bps = minute.writes.map(|v| (v / u128::from(minute.count)) as u64);
        detail.rollup = Some((minute.first, minute.count));
        out.push((sample, detail));
    }

    fn aggregate(&mut self, point: Observation, out: &mut Vec<Observation>) {
        let (sample, detail) = &point;
        let writes = detail.write_bps.map(u128::from);
        if let Some(minute) = &mut self.minute
            && minute.first / MINUTE == sample.timestamp_ns / MINUTE
        {
            minute.count += 1;
            minute.cpu += sample.cpu_percent;
            minute.rss += i128::from(sample.memory_bytes);
            // A missing counter makes the entire minute's rate unknown.
            minute.writes = minute.writes.zip(writes).map(|(sum, value)| sum + value);
            minute.latest = point;
            return;
        }
        self.emit_minute(out);
        self.minute = Some(Minute {
            first: sample.timestamp_ns,
            count: 1,
            cpu: sample.cpu_percent,
            rss: i128::from(sample.memory_bytes),
            writes,
            latest: point,
        });
    }

    fn finish(&mut self, out: &mut Vec<Observation>) {
        while let Some(p) = self.recent.pop_front() {
            self.aggregate(p, out);
        }
        self.emit_minute(out);
    }

    fn observe(&mut self, point: Observation, out: &mut Vec<Observation>) {
        let now = point.0.timestamp_ns;
        let previous = self.last.replace(now);
        if previous.is_none_or(|last| now <= last || now.saturating_sub(last) > 5 * SECOND) {
            self.finish(out);
            self.detail_until = 0;
            // Publish discovery immediately so a manual capture can precede the first minute.
            if point.1.finding.is_none() {
                out.push(point);
                return;
            }
        }
        while self
            .recent
            .front()
            .is_some_and(|p| p.0.timestamp_ns < now.saturating_sub(CONTEXT))
        {
            if let Some(p) = self.recent.pop_front() {
                self.aggregate(p, out);
            }
        }
        if point.1.finding.is_some() {
            self.emit_minute(out);
            out.extend(self.recent.drain(..));
            self.detail_until = now.saturating_add(CONTEXT);
        }
        if now <= self.detail_until {
            out.push(point);
        } else {
            self.recent.push_back(point);
        }
    }
}

/// Independent compaction windows keyed by PID and process generation.
#[derive(Default)]
pub(crate) struct ResourceRollup {
    histories: HashMap<(i32, u64), History>,
}

impl ResourceRollup {
    /// Feed one complete sampling tick. Missing generations flush their partial minute.
    pub(crate) fn tick(&mut self, samples: Vec<Observation>, out: &mut Vec<Observation>) {
        for point in samples {
            let key = (point.0.pid, point.1.process_start_ticks);
            let history = self.histories.entry(key).or_default();
            history.seen = true;
            history.observe(point, out);
        }
        self.histories.retain(|_, history| {
            if std::mem::take(&mut history.seen) {
                true
            } else {
                history.finish(out);
                false
            }
        });
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;
    fn point(s: i64, g: u64, event: bool) -> Observation {
        (
            ResourceSample {
                timestamp_ns: s * SECOND,
                pid: 42,
                agent_name: None,
                cpu_percent: s as f64,
                memory_bytes: 2 * s,
            },
            ResourceDetails {
                process_start_ticks: g,
                rollup: None,
                write_bps: (s != 5).then_some(s as u64),
                finding: event.then(|| json!({"events":[]})),
            },
        )
    }
    #[test]
    fn overlapping_windows_preserve_each_second_once() {
        let mut rollup = ResourceRollup::default();
        let mut rows = Vec::new();
        for s in 1..=240 {
            rollup.tick(vec![point(s, 1, s == 100 || s == 126)], &mut rows);
            if s == 100 {
                assert_eq!(rows.last().unwrap().0.timestamp_ns, 100 * SECOND);
            }
        }
        rollup.tick(vec![], &mut rows);
        let mut coverage = vec![0u8; 241];
        for (p, d) in rows {
            let end = p.timestamp_ns / SECOND;
            let (start, count) = d.rollup.unwrap_or((p.timestamp_ns, 1));
            let start = start / SECOND;
            assert_eq!(end - start + 1, i64::from(count));
            if count > 1 {
                assert_eq!(start / 60, end / 60);
                assert_eq!(p.memory_bytes, start + end);
                assert_eq!(p.cpu_percent, (start + end) as f64 / 2.0);
                assert_eq!(
                    d.write_bps,
                    (!(start..=end).contains(&5)).then_some(((start + end) / 2) as u64)
                );
            }
            if (70..=156).contains(&end) {
                assert!(d.rollup.is_none());
            }
            for s in start..=end {
                coverage[s as usize] += 1;
            }
        }
        assert!(coverage[1..].iter().all(|&n| n == 1));
    }

    #[test]
    fn minute_keeps_latest_identity_and_uses_wide_sums() {
        let mut rollup = ResourceRollup::default();
        let mut rows = Vec::new();
        for sec in 1..=60 {
            let (mut sample, mut detail) = point(sec, 7, false);
            sample.agent_name = Some(format!("agent-{sec}"));
            sample.memory_bytes = i64::MAX;
            detail.write_bps = Some(u64::MAX);
            rollup.tick(vec![(sample, detail)], &mut rows);
        }
        rollup.tick(Vec::new(), &mut rows);
        assert_eq!(rows.len(), 3);
        let (sample, detail) = &rows[1];
        assert_eq!(sample.agent_name.as_deref(), Some("agent-59"));
        assert_eq!(sample.timestamp_ns, 59 * SECOND);
        assert_eq!(sample.memory_bytes, i64::MAX);
        assert_eq!(detail.write_bps, Some(u64::MAX));
        assert_eq!(detail.rollup, Some((2 * SECOND, 58)));
        assert_eq!(rows[2].1.rollup, Some((60 * SECOND, 1)));
    }

    #[test]
    fn exits_gaps_and_pid_reuse_seal_partial_minutes() {
        let mut rollup = ResourceRollup::default();
        let mut rows = Vec::new();
        for (sec, g) in [(1, 7), (2, 7), (3, 7), (16, 7), (17, 7), (18, 8), (19, 8)] {
            rollup.tick(vec![point(sec, g, false)], &mut rows);
        }
        rollup.tick(vec![], &mut rows);
        let sum = |g| {
            rows.iter()
                .filter(|(_, d)| d.process_start_ticks == g)
                .map(|(_, d)| d.rollup.map_or(1, |r| r.1))
                .sum::<u32>()
        };
        assert_eq!((sum(7), sum(8)), (5, 2));
        assert!(rows.iter().all(|(p, d)| {
            d.rollup
                .is_none_or(|(start, _)| p.timestamp_ns - start <= SECOND)
        }));
    }
}
