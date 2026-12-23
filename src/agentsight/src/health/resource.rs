//! Periodic CPU, resident-memory and write monitoring for discovered Agent processes.

mod anomaly;
mod batch;
#[cfg(all(test, feature = "server"))]
mod batch_tests;
mod diagnostics;
mod rollup;
use anomaly::{Monitor, Writes};
use batch::{ResourceBatch, apply_requests};
use diagnostics::{Diagnose, Diagnostics};
use rollup::{Observation, ResourceRollup};

use std::collections::HashMap;
use std::path::Path;
use std::sync::atomic::AtomicBool;
use std::sync::{Arc, RwLock};
#[cfg(test)]
use std::time::Duration;
use std::time::{Instant, SystemTime, UNIX_EPOCH};

use procfs::process::Process;

use crate::storage::sqlite::{GenAISqliteStore, ResourceDetails, ResourceSample};

const SAMPLE_INTERVAL_SECS: u64 = 1;

#[derive(Debug, Clone, Copy)]
struct CpuBaseline {
    process_start_ticks: u64,
    cpu_ticks: u64,
    sampled_at: Instant,
}

/// Open `<root>/<pid>` through a possibly bind-mounted procfs root.
///
/// `Process::new` hardcodes `/proc`, which in an observer container resolves
/// its own pid namespace and would sample an unrelated process that happens to
/// share the pid, or miss the agent entirely. `root` is a parameter so the
/// lookup can be tested against a fixture procfs.
fn open_process(root: &Path, pid: u32) -> Result<Process, procfs::ProcError> {
    Process::new_with_root(root.join(pid.to_string()))
}

struct ResourceSampler {
    auto_file_diagnosis: bool,
    baselines: HashMap<u32, CpuBaseline>,
    monitors: HashMap<u32, Monitor>,
    ticks_per_second: u64,
}

impl ResourceSampler {
    fn new(auto_file_diagnosis: bool) -> Self {
        Self {
            auto_file_diagnosis,
            baselines: HashMap::new(),
            monitors: HashMap::new(),
            ticks_per_second: procfs::ticks_per_second(),
        }
    }

    fn sample_once(&mut self, targets: &HashMap<u32, String>) -> Vec<Observation> {
        self.baselines.retain(|pid, _| targets.contains_key(pid));
        self.monitors.retain(|pid, _| targets.contains_key(pid));

        let mut samples = Vec::with_capacity(targets.len());
        for (&pid, agent_name) in targets {
            match self.sample_process(pid, agent_name) {
                Ok(Some(sample)) => samples.push(sample),
                Ok(None) => {}
                Err(error) => {
                    self.monitors.remove(&pid);
                    self.baselines.remove(&pid);
                    log::debug!("Resource sample skipped for pid={pid}: {error}");
                }
            }
        }
        samples
    }

    fn sample_process(
        &mut self,
        pid: u32,
        agent_name: &str,
    ) -> Result<Option<Observation>, procfs::ProcError> {
        let process = open_process(crate::utils::procfs::proc_root(), pid)?;
        let stat = process.stat()?;
        let now = Instant::now();
        let current = CpuBaseline {
            process_start_ticks: stat.starttime,
            cpu_ticks: stat.utime.saturating_add(stat.stime),
            sampled_at: now,
        };
        let writes = match process.io() {
            Ok(io) => Some(Writes {
                write_bytes: io.write_bytes,
                cancelled_write_bytes: io.cancelled_write_bytes,
                wchar: io.wchar,
                syscw: io.syscw,
            }),
            Err(error) => {
                log::debug!("Write counters unavailable for pid={pid}: {error}");
                None
            }
        };
        let monitor = self.monitors.entry(pid).or_default();
        let write_bps = monitor.write_rate(now, stat.starttime, writes);
        let finding = monitor.observe(
            now,
            stat.starttime,
            current.cpu_ticks,
            self.ticks_per_second,
            writes,
            self.auto_file_diagnosis,
        );
        if let Some(ref finding) = finding {
            log::info!("Resource anomaly pid={pid} agent={agent_name}: {finding}");
        }
        let previous = self.baselines.insert(pid, current);
        let Some(previous) = previous else {
            return Ok(None);
        };

        // A reused PID represents a different process and must start a fresh baseline.
        if previous.process_start_ticks != current.process_start_ticks {
            return Ok(None);
        }

        let detail = ResourceDetails {
            rollup: None,
            process_start_ticks: stat.starttime,
            write_bps,
            finding,
        };
        let cpu_percent = compute_cpu_percent(
            previous.cpu_ticks,
            current.cpu_ticks,
            current
                .sampled_at
                .duration_since(previous.sampled_at)
                .as_secs_f64(),
            self.ticks_per_second,
        );
        let memory_bytes = process
            .status()
            .ok()
            .and_then(|status| status.vmrss)
            .map(|kib| kib.saturating_mul(1024))
            .unwrap_or_else(|| stat.rss.saturating_mul(procfs::page_size()));
        let timestamp_ns = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|duration| duration.as_nanos().min(i64::MAX as u128) as i64)
            .unwrap_or(0);

        let sample = ResourceSample {
            timestamp_ns,
            pid: pid as i32,
            agent_name: Some(agent_name.to_string()),
            cpu_percent,
            memory_bytes: memory_bytes.min(i64::MAX as u64) as i64,
        };
        Ok(Some((sample, detail)))
    }
}

fn compute_cpu_percent(
    previous_ticks: u64,
    current_ticks: u64,
    elapsed_secs: f64,
    ticks_per_second: u64,
) -> f64 {
    if elapsed_secs <= 0.0 || ticks_per_second == 0 {
        return 0.0;
    }
    let cpu_secs = current_ticks.saturating_sub(previous_ticks) as f64 / ticks_per_second as f64;
    cpu_secs / elapsed_secs * 100.0
}

pub(crate) fn start_resource_sampler(
    store: Arc<GenAISqliteStore>,
    targets: Arc<RwLock<HashMap<u32, String>>>,
    stop: Arc<AtomicBool>,
    auto_file_diagnosis: bool,
    diagnose: Diagnose,
) -> std::io::Result<std::thread::JoinHandle<()>> {
    std::thread::Builder::new()
        .name("agent-resource-sampler".to_string())
        .spawn(move || {
            let mut sampler = ResourceSampler::new(auto_file_diagnosis);
            let mut diagnostics = Diagnostics::default();
            let mut batch = ResourceBatch::new();
            let mut rollup = ResourceRollup::default();
            let mut schedule = |sample: &ResourceSample, finding: &serde_json::Value| {
                diagnostics.schedule(sample, finding, &store, &stop, diagnose);
            };
            // Establish baselines before the first one-second interval.
            let initial = targets
                .read()
                .map(|guard| guard.clone())
                .unwrap_or_default();
            let _ = sampler.sample_once(&initial);
            while crate::utils::thread::sleep_or_stop(&stop, SAMPLE_INTERVAL_SECS) {
                let current = targets
                    .read()
                    .map(|guard| guard.clone())
                    .unwrap_or_default();
                let mut samples = sampler.sample_once(&current);
                let now = crate::utils::epoch_nanos(SystemTime::now()) as i64;
                match store.take_file_requests(now) {
                    Ok(requests) => apply_requests(&mut samples, requests),
                    Err(error) => log::warn!("Could not read file diagnosis requests: {error}"),
                }
                rollup.tick(samples, &mut batch.rows);
                // A short-lived target may already have exited when its last samples are due.
                if batch.due(Instant::now()) {
                    batch.flush(&store, &mut schedule);
                }
            }
            rollup.tick(Vec::new(), &mut batch.rows);
            batch.flush(&store, schedule);
            diagnostics.join();
        })
}

#[cfg(test)]
mod tests {
    use std::collections::HashMap;
    use std::sync::atomic::AtomicBool;
    use std::sync::{Arc, RwLock};
    use std::time::Duration;

    use super::{
        CpuBaseline, ResourceSampler, compute_cpu_percent, open_process, start_resource_sampler,
    };
    use crate::storage::sqlite::GenAISqliteStore;

    /// Above the kernel's `PID_MAX_LIMIT` (2^22), so the real procfs can never
    /// hold this pid and a successful read proves the fixture root was used.
    const FIXTURE_PID: u32 = 2_000_000_000;

    #[test]
    fn fixture_process_stats_are_read_from_the_configured_root() {
        let root = std::env::temp_dir().join(format!(
            "agentsight-resource-root-{}-{FIXTURE_PID}",
            std::process::id()
        ));
        let _ = std::fs::remove_dir_all(&root);
        let pid_dir = root.join(FIXTURE_PID.to_string());
        std::fs::create_dir_all(&pid_dir).expect("create fixture pid dir");
        // Same synthetic stat shape as enforcement::target tests: fields 14/15
        // are utime/stime, field 22 starttime and field 24 rss.
        std::fs::write(
            pid_dir.join("stat"),
            "4242 (fixture) S 1 4242 4242 0 -1 4194304 100 0 0 0 10 5 0 0 20 0 1 0 12345 1000 100 18446744073709551615 0 0 0 0 0 0 0 0 0 0 0 0 17 0 0 0 0 0 0\n",
        )
        .expect("write fixture stat");
        std::fs::write(
            pid_dir.join("status"),
            "Name:\tfixture\nState:\tS (sleeping)\nTgid:\t4242\nPid:\t4242\nPPid:\t1\n\
             TracerPid:\t0\nUid:\t0\t0\t0\t0\nGid:\t0\t0\t0\t0\nFDSize:\t64\nGroups:\t0\n\
             VmRSS:\t2048 kB\nThreads:\t1\nSigQ:\t0/1000\nSigPnd:\t0000000000000000\n\
             ShdPnd:\t0000000000000000\nSigBlk:\t0000000000000000\nSigIgn:\t0000000000000000\n\
             SigCgt:\t0000000000000000\nCapInh:\t0000000000000000\n\
             CapPrm:\t0000000000000000\nCapEff:\t0000000000000000\n",
        )
        .expect("write fixture status");

        assert!(procfs::process::Process::new(FIXTURE_PID as i32).is_err());

        let process = open_process(&root, FIXTURE_PID).expect("open fixture process");
        let stat = process.stat().expect("parse fixture stat");
        let status = process.status().expect("parse fixture status");
        assert_eq!(stat.starttime, 12_345);
        assert_eq!(stat.utime.saturating_add(stat.stime), 15);
        assert_eq!(stat.rss, 100);
        assert_eq!(status.vmrss, Some(2048));

        let _ = std::fs::remove_dir_all(&root);
    }

    #[test]
    fn cpu_percent_uses_process_time_delta() {
        let percent = compute_cpu_percent(100, 150, 1.0, 100);
        assert!((percent - 50.0).abs() < f64::EPSILON);
    }

    #[test]
    fn cpu_percent_can_exceed_one_core() {
        let percent = compute_cpu_percent(100, 350, 1.0, 100);
        assert!((percent - 250.0).abs() < f64::EPSILON);
    }

    #[test]
    fn cpu_percent_handles_invalid_intervals() {
        assert_eq!(compute_cpu_percent(100, 200, 0.0, 100), 0.0);
        assert_eq!(compute_cpu_percent(100, 200, 1.0, 0), 0.0);
        assert_eq!(compute_cpu_percent(200, 100, 1.0, 100), 0.0);
    }

    #[test]
    fn sampler_establishes_and_uses_a_process_baseline() {
        let pid = std::process::id();
        let mut sampler = ResourceSampler::new(false);
        let mut targets = HashMap::new();
        targets.insert(pid, "test-agent".to_string());

        assert!(sampler.sample_once(&targets).is_empty());
        std::thread::sleep(Duration::from_millis(5));
        let samples = sampler.sample_once(&targets);

        assert_eq!(samples.len(), 1);
        let (sample, _) = &samples[0];
        assert_eq!(sample.pid, pid as i32);
        assert_eq!(sample.agent_name.as_deref(), Some("test-agent"));
        assert!(sample.memory_bytes > 0);
        assert!(sample.cpu_percent >= 0.0);
    }

    #[test]
    fn sampler_skips_dead_processes_and_discards_stale_baselines() {
        let mut sampler = ResourceSampler::new(false);
        let dead_pid = u32::MAX;
        assert!(sampler.sample_process(dead_pid, "dead").is_err());

        sampler.baselines.insert(
            42,
            CpuBaseline {
                process_start_ticks: 1,
                cpu_ticks: 1,
                sampled_at: std::time::Instant::now(),
            },
        );
        let targets = HashMap::new();
        assert!(sampler.sample_once(&targets).is_empty());
        assert!(sampler.baselines.is_empty());
    }

    #[test]
    fn sampler_rejects_a_reused_pid_baseline() {
        let pid = std::process::id();
        let process = procfs::process::Process::new(pid as i32).expect("current process");
        let stat = process.stat().expect("current process stat");
        let mut sampler = ResourceSampler::new(false);
        sampler.baselines.insert(
            pid,
            CpuBaseline {
                process_start_ticks: stat.starttime.saturating_add(1),
                cpu_ticks: stat.utime.saturating_add(stat.stime),
                sampled_at: std::time::Instant::now(),
            },
        );

        assert!(
            sampler
                .sample_process(pid, "test-agent")
                .expect("sample")
                .is_none()
        );
    }

    #[test]
    fn sampler_thread_honors_stop_flag() {
        let path = std::env::temp_dir().join(format!(
            "agentsight-resource-sampler-{}.db",
            std::process::id()
        ));
        let store = Arc::new(
            GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
                .expect("resource store"),
        );
        let targets = Arc::new(RwLock::new(HashMap::new()));
        let stop = Arc::new(AtomicBool::new(false));
        let handle = start_resource_sampler(store, targets, stop, false, |_, _, _| unreachable!())
            .expect("sampler thread");
        handle.join().expect("sampler thread join");

        let _ = std::fs::remove_file(&path);
        let _ = std::fs::remove_file(format!("{}-wal", path.display()));
        let _ = std::fs::remove_file(format!("{}-shm", path.display()));
    }
}
