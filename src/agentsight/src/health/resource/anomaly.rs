//! Process-local resource rules. Rates use elapsed time even when polling drifts.

use std::collections::VecDeque;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

const WINDOW: Duration = Duration::from_secs(10);
const MAX_GAP: Duration = Duration::from_secs(5);
const HOUR: Duration = Duration::from_secs(3600);
const WRITE_BUDGET: u64 = 1 << 30;
const WRITE_RATE: f64 = 1_048_576.0;
const CPU_PERCENT: f64 = 95.0;
const SUSTAINED_WINDOWS: u8 = 3;

/// Cumulative process counters. Storage accounting includes waited-for children.
#[derive(Clone, Copy, Default, Debug, serde::Serialize)]
pub(super) struct Writes {
    pub(super) write_bytes: u64,
    pub(super) cancelled_write_bytes: u64,
    pub(super) wchar: u64,
    pub(super) syscw: u64,
}

impl Writes {
    fn delta(self, old: Self) -> Option<Self> {
        Some(Self {
            write_bytes: self.write_bytes.checked_sub(old.write_bytes)?,
            cancelled_write_bytes: self
                .cancelled_write_bytes
                .checked_sub(old.cancelled_write_bytes)?,
            wchar: self.wchar.checked_sub(old.wchar)?,
            syscw: self.syscw.checked_sub(old.syscw)?,
        })
    }
}

#[derive(Default)]
struct Rule {
    consecutive: u8,
    active: bool,
}

impl Rule {
    // Emit transitions only. An unobserved interval cannot establish recovery.
    fn evaluate(&mut self, exceeded: bool, required: u8) -> Option<&'static str> {
        self.consecutive = if exceeded {
            self.consecutive.saturating_add(1)
        } else {
            0
        };
        let active = self.consecutive >= required;
        if self.active == active {
            return None;
        }
        self.active = active;
        Some(if active { "triggered" } else { "recovered" })
    }
}

#[derive(Default)]
struct Disk {
    previous: Option<Writes>,
    // One boundary per completed window, at most 361 entries per process.
    boundaries: VecDeque<(Instant, Writes)>,
    rate: Rule,
    budget: Rule,
}

impl Disk {
    fn observe(&mut self, now: Instant, writes: Writes, events: &mut Vec<Value>) {
        if let Some(old) = self.previous
            && writes.delta(old).is_none()
        {
            *self = Self::default();
        }
        self.previous = Some(writes);
        let Some(&(start, base)) = self.boundaries.back() else {
            self.boundaries.push_back((now, writes));
            return;
        };
        let elapsed = now.duration_since(start);
        if elapsed < WINDOW {
            return;
        }
        self.boundaries.push_back((now, writes));
        while self
            .boundaries
            .front()
            .is_some_and(|(t, _)| now.duration_since(*t) > HOUR)
        {
            self.boundaries.pop_front();
        }
        let Some(delta) = writes.delta(base) else {
            return;
        };
        let rate = delta.write_bytes as f64 / elapsed.as_secs_f64();
        if let Some(state) = self.rate.evaluate(rate >= WRITE_RATE, SUSTAINED_WINDOWS) {
            events.push(json!({
                "kind": "sustained_disk_write", "state": state,
                "window_ms": elapsed.as_millis(), "delta": delta,
                "bytes_per_second": rate, "threshold_bytes_per_second": WRITE_RATE,
                "required_windows": SUSTAINED_WINDOWS
            }));
        }
        if let Some(&(first, baseline)) = self.boundaries.front()
            && let Some(total) = writes.delta(baseline)
            && let Some(state) = self.budget.evaluate(total.write_bytes >= WRITE_BUDGET, 1)
        {
            events.push(json!({
                "kind": "disk_write_budget", "state": state,
                "window_ms": now.duration_since(first).as_millis(), "delta": total,
                "threshold_bytes": WRITE_BUDGET
            }));
        }
    }
}

/// One instance per tracked PID. Lost coverage starts a fresh observation period.
#[derive(Default)]
pub(super) struct Monitor {
    last: Option<(u64, Instant)>,
    cpu_window: Option<(Instant, u64)>,
    cpu: Rule,
    disk: Disk,
}

impl Monitor {
    /// Compute a chart point before advancing the baseline used by the alert rules.
    pub(super) fn write_rate(
        &self,
        now: Instant,
        start_ticks: u64,
        counters: Option<Writes>,
    ) -> Option<u64> {
        let (start, last) = self.last?;
        let elapsed = now.checked_duration_since(last)?;
        if start != start_ticks || elapsed.is_zero() || elapsed > MAX_GAP {
            return None;
        }
        let delta = counters?.delta(self.disk.previous?)?;
        Some((delta.write_bytes as f64 / elapsed.as_secs_f64()).round() as u64)
    }

    /// Returns sparse evidence independently of LLM activity or session identity.
    pub(super) fn observe(
        &mut self,
        now: Instant,
        start_ticks: u64,
        cpu_ticks: u64,
        ticks_per_second: u64,
        writes: Option<Writes>,
        auto_file_diagnosis: bool,
    ) -> Option<Value> {
        if self.last.is_some_and(|(start, last)| {
            start != start_ticks || now <= last || now.duration_since(last) > MAX_GAP
        }) {
            *self = Self::default();
        }
        self.last = Some((start_ticks, now));
        let mut events = Vec::new();
        let was_fast = self.disk.rate.active;
        let was_over_budget = self.disk.budget.active;
        match writes {
            Some(counters) => self.disk.observe(now, counters, &mut events),
            None => self.disk = Disk::default(),
        }
        let (start, ticks) = *self.cpu_window.get_or_insert((now, cpu_ticks));
        let elapsed = now.duration_since(start);
        if cpu_ticks < ticks || ticks_per_second == 0 {
            self.cpu_window = None;
            self.cpu = Rule::default();
        } else if elapsed >= WINDOW {
            let percent = (cpu_ticks - ticks) as f64 * 100.0
                / (ticks_per_second as f64 * elapsed.as_secs_f64());
            self.cpu_window = Some((now, cpu_ticks));
            if let Some(state) = self.cpu.evaluate(percent >= CPU_PERCENT, SUSTAINED_WINDOWS) {
                events.push(json!({
                    "kind": "sustained_cpu", "state": state, "cpu_percent": percent,
                    "threshold_percent": CPU_PERCENT, "required_windows": SUSTAINED_WINDOWS,
                    "window_ms": elapsed.as_millis()
                }));
            }
        }
        if events.is_empty() {
            return None;
        }
        let mut finding = json!({"process_start_ticks": start_ticks, "events": events});
        if auto_file_diagnosis
            && ((self.disk.rate.active && !was_fast)
                || (self.disk.budget.active && !was_over_budget))
        {
            finding["file_diagnosis"] = json!({"status": "pending"});
        }
        Some(finding)
    }
}
