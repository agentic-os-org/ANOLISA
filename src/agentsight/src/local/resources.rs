//! macOS process accounting, short-lived file inspection and the shared resource store.
#[path = "../health/resource/anomaly.rs"]
mod anomaly;
#[path = "../health/resource/batch.rs"]
mod batch;
#[path = "../health/resource/diagnostics.rs"]
mod diagnostics;
mod files;
#[path = "../storage/sqlite/genai/resource.rs"]
mod records;
#[path = "../storage/sqlite/genai/resource_schema.rs"]
mod resource_schema;
#[path = "../health/resource/rollup.rs"]
mod rollup;

use crate::config::CmdlineRule;
use agentsight_sqlite_lifecycle::{ConnectionMode, ConnectionOptions, open_connection};
use batch::{ResourceBatch, apply_requests};
pub(crate) use records::{ResourceDetails, ResourceSample};
use rollup::{Observation, ResourceRollup};
use std::collections::HashMap;
use std::path::Path;
use std::sync::{Arc, Mutex, atomic::AtomicBool};
use std::time::{Duration, Instant, SystemTime};

/// Resource tables in the local GenAI database.
pub(crate) struct GenAISqliteStore {
    conn: Mutex<rusqlite::Connection>,
}

impl GenAISqliteStore {
    /// Only the collector creates or migrates the resource tables.
    pub(crate) fn open(path: &Path, create: bool) -> anyhow::Result<Self> {
        let mode = if create {
            ConnectionMode::ReadWriteCreate
        } else {
            ConnectionMode::ReadWriteExisting
        };
        let conn = open_connection(
            path,
            ConnectionOptions {
                mode,
                ..Default::default()
            },
        )?;
        if create {
            resource_schema::initialize(&conn)?;
        }
        Ok(Self {
            conn: Mutex::new(conn),
        })
    }

    /// Expire old samples and prune oldest records under capacity pressure.
    pub(crate) fn maintain(&self, days: u64, limit_mb: u64) -> anyhow::Result<()> {
        let conn = self
            .conn
            .lock()
            .map_err(|_| anyhow::anyhow!("resource store poisoned"))?;
        let now = crate::utils::epoch_nanos(SystemTime::now()) as i64;
        if days > 0 {
            let cutoff = now.saturating_sub(
                i64::try_from(days)
                    .unwrap_or(i64::MAX)
                    .saturating_mul(86_400_000_000_000),
            );
            conn.execute(
                "DELETE FROM agent_resource_samples WHERE timestamp_ns < ?1",
                [cutoff],
            )?;
        }
        if limit_mb != 0 {
            let size: i64 = conn.query_row("SELECT (page_count - freelist_count) * page_size FROM pragma_page_count, pragma_freelist_count, pragma_page_size", [], |r|r.get(0))?;
            if size as u64 > limit_mb.saturating_mul(1 << 20) {
                conn.execute("DELETE FROM agent_resource_samples WHERE id IN (SELECT id FROM agent_resource_samples ORDER BY timestamp_ns LIMIT 2048)", [])?;
            }
        }
        Ok(())
    }
}

unsafe extern "C" {
    fn agentsight_timebase(numer: *mut u32, denom: *mut u32) -> i32;
}

struct Usage {
    generation: u64,
    cpu_ns: u64,
    rss: u64,
    written: u64,
}

fn usage(pid: i32) -> std::io::Result<Usage> {
    static TIMEBASE: std::sync::OnceLock<Option<(u32, u32)>> = std::sync::OnceLock::new();
    let (numer, denom) = TIMEBASE
        .get_or_init(|| {
            let (mut n, mut d) = (0, 0);
            // Both outputs are initialized on success by the Darwin SDK shim.
            (unsafe { agentsight_timebase(&mut n, &mut d) } != 0).then_some((n, d))
        })
        .ok_or_else(|| std::io::Error::other("missing Mach timebase"))?;
    let ns = |ticks: u128| ticks * u128::from(numer) / u128::from(denom);
    let mut info = std::mem::MaybeUninit::<libc::rusage_info_v2>::uninit();
    // The flavor selects this exact Darwin ABI. The kernel initializes it on success.
    if unsafe { libc::proc_pid_rusage(pid, libc::RUSAGE_INFO_V2, info.as_mut_ptr().cast()) } != 0 {
        return Err(std::io::Error::last_os_error());
    }
    let raw = unsafe { info.assume_init() };
    Ok(Usage {
        // Microseconds since boot remain exactly representable in a browser on long-running Intel Macs.
        generation: (ns(u128::from(raw.ri_proc_start_abstime)) / 1000) as u64,
        cpu_ns: ns(u128::from(raw.ri_user_time) + u128::from(raw.ri_system_time)) as u64,
        rss: raw.ri_resident_size,
        written: raw.ri_diskio_byteswritten,
    })
}

fn discover(sys: &mut sysinfo::System, rules: &[CmdlineRule]) -> HashMap<i32, (String, u64)> {
    use sysinfo::{ProcessRefreshKind, ProcessesToUpdate, UpdateKind};
    sys.refresh_processes_specifics(
        ProcessesToUpdate::All,
        true,
        ProcessRefreshKind::nothing().with_cmd(UpdateKind::Always),
    );
    let mut targets = HashMap::new();
    for (pid, process) in sys.processes() {
        let args: Vec<_> = process
            .cmd()
            .iter()
            .map(|arg| arg.to_string_lossy().into_owned())
            .collect();
        let matches = |rule: &&CmdlineRule| {
            !rule.patterns.is_empty()
                && crate::cmdline_match::match_cmdline_glob(&rule.patterns, &args)
        };
        if rules.iter().filter(|r| !r.allow).any(|r| matches(&r)) {
            continue;
        }
        if let Some(rule) = rules.iter().filter(|r| r.allow).find(matches) {
            let pid = pid.as_u32() as i32;
            if let Ok(info) = usage(pid) {
                targets.insert(
                    pid,
                    (
                        rule.agent_name
                            .clone()
                            .unwrap_or_else(|| "Custom Agent".into()),
                        info.generation,
                    ),
                );
            }
        }
    }
    targets
}

/// Sample configured process generations until the local tracer stops.
pub(crate) fn collect(
    store: Arc<GenAISqliteStore>,
    rules: Vec<CmdlineRule>,
    auto: bool,
    running: Arc<AtomicBool>,
) {
    let mut sys = sysinfo::System::new();
    let mut targets = discover(&mut sys, &rules);
    let mut discovered = Instant::now();
    let mut monitors = HashMap::new();
    let mut rollup = ResourceRollup::default();
    let mut batch = ResourceBatch::new();
    let mut diagnostics = diagnostics::Diagnostics::default();
    let mut schedule = |sample: &ResourceSample, finding: &serde_json::Value| {
        diagnostics.schedule(sample, finding, &store, &running, files::capture)
    };
    while crate::utils::thread::sleep_or_stop(&running, 1) {
        if discovered.elapsed() >= Duration::from_secs(10) {
            targets = discover(&mut sys, &rules);
            discovered = Instant::now();
        }
        let now = Instant::now();
        let timestamp = crate::utils::epoch_nanos(SystemTime::now()) as i64;
        let mut samples: Vec<Observation> = Vec::new();
        targets.retain(|&pid, (name, generation)| {
            let Ok(info) = usage(pid) else {
                return false;
            };
            if info.generation != *generation {
                return false;
            }
            let cpu = info.cpu_ns;
            let counters = Some(anomaly::Writes {
                write_bytes: info.written,
                ..Default::default()
            });
            let (monitor, previous) = monitors
                .entry((pid, *generation))
                .or_insert_with(|| (anomaly::Monitor::default(), None::<(u64, Instant)>));
            let rate = monitor.write_rate(now, *generation, counters);
            let mut finding = monitor.observe(now, *generation, cpu, 1_000_000_000, counters, auto);
            // Darwin reports storage bytes but no logical-write or cancellation counters.
            if let Some(events) = finding.as_mut().and_then(|f| f["events"].as_array_mut()) {
                for event in events {
                    if let Some(delta) = event.get_mut("delta").and_then(|v| v.as_object_mut()) {
                        for key in ["syscw", "wchar", "cancelled_write_bytes"] {
                            delta.remove(key);
                        }
                    }
                }
            }
            if let Some((old, at)) = previous.replace((cpu, now)) {
                samples.push((
                    ResourceSample {
                        timestamp_ns: timestamp,
                        pid,
                        agent_name: Some(name.clone()),
                        cpu_percent: cpu.saturating_sub(old) as f64
                            / 1e7
                            / now.duration_since(at).as_secs_f64(),
                        memory_bytes: info.rss as i64,
                    },
                    ResourceDetails {
                        rollup: None,
                        process_start_ticks: *generation,
                        write_bps: rate,
                        finding,
                    },
                ));
            }
            true
        });
        monitors
            .retain(|(pid, generation), _| targets.get(pid).is_some_and(|(_, g)| g == generation));
        match store.take_file_requests(timestamp) {
            Ok(requests) => apply_requests(&mut samples, requests),
            Err(e) => log::warn!("Could not claim macOS diagnosis requests: {e}"),
        }
        rollup.tick(samples, &mut batch.rows);
        if batch.due(now) {
            batch.flush(&store, &mut schedule);
        }
    }
    rollup.tick(vec![], &mut batch.rows);
    batch.flush(&store, schedule);
    diagnostics.join();
}
