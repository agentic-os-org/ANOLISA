//! Replay process accounting on any host, independently of Linux probe support.

#[path = "../src/health/resource/anomaly.rs"]
mod anomaly;

use std::time::{Duration, Instant};

use anomaly::{Monitor, Writes};
use serde_json::Value;

const MIB: u64 = 1 << 20;

#[cfg(target_os = "linux")]
#[test]
#[ignore = "runs the real trace command and requires Linux eBPF privileges"]
fn trace_batches_idle_samples_and_flushes_a_partial_batch_on_sigint() {
    use std::process::{Child, Command};

    struct Tracer(Child);
    impl Drop for Tracer {
        fn drop(&mut self) {
            let _ = self.0.kill();
            let _ = self.0.wait();
        }
    }

    let dir = tempfile::tempdir().unwrap();
    let config_path = dir.path().join("config.json");
    let mut config: Value = serde_json::from_str(include_str!("../agentsight.json")).unwrap();
    config["features"]["resource_sampling"] = true.into();
    config["features"]["sqlite_storage"]["enabled"] = true.into();
    config["storage"]["base_path"] = serde_json::json!(dir.path());
    config["cmdline"]["allow"] = serde_json::json!([
        {"rule":[std::env::current_exe().unwrap()], "agent_name":"BatchTest"}
    ]);
    std::fs::write(&config_path, config.to_string()).unwrap();
    let mut tracer = Tracer(
        Command::new(env!("CARGO_BIN_EXE_agentsight"))
            .args(["trace", "--config"])
            .arg(config_path)
            .spawn()
            .unwrap(),
    );
    let count = || -> rusqlite::Result<u64> {
        let db = rusqlite::Connection::open_with_flags(
            dir.path().join("genai_events.db"),
            rusqlite::OpenFlags::SQLITE_OPEN_READ_ONLY,
        )?;
        db.query_row(
            "SELECT count(*) FROM agent_resource_samples WHERE pid=?1",
            [std::process::id()],
            |row| row.get(0),
        )
    };
    let deadline = Instant::now() + Duration::from_secs(20);
    let first = loop {
        assert!(tracer.0.try_wait().unwrap().is_none(), "trace exited early");
        if let Ok(n @ 1..) = count() {
            break n;
        }
        assert!(Instant::now() < deadline, "no samples found: {:?}", count());
        std::thread::sleep(Duration::from_millis(100));
    };
    assert_eq!(
        first, 1,
        "publish the discovered process before its first minute"
    );
    std::thread::sleep(Duration::from_millis(2200));
    assert_eq!(count().unwrap(), first);
    assert!(
        Command::new("kill")
            .args(["-INT", &tracer.0.id().to_string()])
            .status()
            .unwrap()
            .success()
    );
    let deadline = Instant::now() + Duration::from_secs(15);
    loop {
        if let Some(status) = tracer.0.try_wait().unwrap() {
            assert!(status.success(), "trace failed: {status}");
            break;
        }
        assert!(Instant::now() < deadline, "trace did not stop after SIGINT");
        std::thread::sleep(Duration::from_millis(100));
    }
    assert!(count().unwrap() > first, "shutdown lost the partial batch");
}

fn writes(bytes: u64) -> Writes {
    Writes {
        write_bytes: bytes,
        wchar: bytes * 2,
        cancelled_write_bytes: bytes / 4,
        syscw: bytes / 4096,
    }
}

fn replay(seconds: u64, sample: impl Fn(u64) -> (u64, u64, Option<Writes>)) -> Vec<(u64, Value)> {
    let mut monitor = Monitor::default();
    let start = Instant::now();
    let mut results = Vec::new();
    for t in 0..=seconds {
        let (identity, ticks, counters) = sample(t);
        let now = start + Duration::from_secs(t);
        if let Some(result) = monitor.observe(now, identity, ticks, 100, counters, true) {
            results.push((t, result));
        }
    }
    results
}

#[test]
fn chart_rates_use_actual_elapsed_time_and_never_bridge_gaps_or_pid_reuse() {
    let mut monitor = Monitor::default();
    let start = Instant::now();
    monitor.observe(start, 5, 0, 100, Some(writes(MIB)), false);
    let later = start + Duration::from_millis(1500);
    assert_eq!(
        monitor.write_rate(later, 5, Some(writes(4 * MIB))),
        Some(2 * MIB)
    );
    assert_eq!(monitor.write_rate(later, 5, Some(writes(MIB))), Some(0));
    assert_eq!(monitor.write_rate(later, 5, None), None);
    assert_eq!(monitor.write_rate(later, 5, Some(writes(0))), None);
    assert_eq!(monitor.write_rate(later, 6, Some(writes(4 * MIB))), None);
    assert_eq!(
        monitor.write_rate(start + Duration::from_secs(7), 5, Some(writes(4 * MIB))),
        None
    );
}

#[test]
fn sustained_background_writes_trigger_once_then_recover_and_rearm() {
    let results = replay(90, |t| {
        let active = t.min(50) + t.saturating_sub(60);
        (77, 0, Some(writes((5_000 + active * 25) * MIB)))
    });
    let times: Vec<_> = results.iter().map(|(t, _)| *t).collect();
    assert_eq!(times, [30, 50, 60, 90]);
    for (time, observation) in &results {
        if *time == 60 {
            assert!(observation.get("file_diagnosis").is_none());
        } else {
            assert_eq!(observation["file_diagnosis"]["status"], "pending");
        }
    }
    assert_eq!(results[0].1["process_start_ticks"], 77);
    let event = &results[0].1["events"][0];
    assert_eq!(event["kind"], "sustained_disk_write");
    assert_eq!(event["state"], "triggered");
    assert_eq!(event["delta"]["write_bytes"], 250 * MIB);
    assert_eq!(event["delta"]["wchar"], 500 * MIB);
    assert_eq!(event["delta"]["syscw"], 250 * MIB / 4096);
    assert_eq!(event["delta"]["cancelled_write_bytes"], 250 * MIB / 4);
    assert_eq!(results[1].1["events"][0]["kind"], "disk_write_budget");
    assert_eq!(results[2].1["events"][0]["state"], "recovered");
    assert_eq!(results[3].1["events"][0]["state"], "triggered");
}

#[test]
fn gradual_accumulation_expires_from_the_rolling_budget() {
    let results = replay(7200, |t| (1, 0, Some(writes(t.min(2048) * MIB / 2))));
    assert_eq!(results.len(), 2);
    assert_eq!(results[0].0, 2050);
    assert_eq!(results[0].1["events"][0]["kind"], "disk_write_budget");
    assert_eq!(results[1].0, 3610);
    assert_eq!(results[1].1["events"][0]["state"], "recovered");
}

#[test]
fn brief_bursts_and_logical_only_writes_do_not_trigger_disk_alerts() {
    let results = replay(80, |t| {
        let mut io = writes(20 * MIB * t.min(10));
        io.wchar = t * 100 * MIB;
        (1, 0, Some(io))
    });
    assert!(results.is_empty());
}

#[test]
fn missing_io_does_not_mask_cpu_or_bridge_disk_windows() {
    let results = replay(50, |t| (1, 95 * t, (t != 25).then(|| writes(t * MIB))));
    assert_eq!(results.len(), 1);
    assert_eq!(results[0].1["events"][0]["kind"], "sustained_cpu");
    assert!(results[0].1.get("file_diagnosis").is_none());
    assert_eq!(results[0].1["events"].as_array().unwrap().len(), 1);
}

#[test]
fn simultaneous_crossings_share_a_sample() {
    let results = replay(50, |t| (1, 100 * t, Some(writes(t * MIB))));
    assert_eq!(results.len(), 1);
    assert_eq!(results[0].1["events"].as_array().unwrap().len(), 2);
}

#[test]
fn identity_change_counter_rollback_and_polling_gap_reset_history() {
    assert!(replay(49, |t| (t / 25, t * 100, Some(writes(t * MIB)))).is_empty());
    assert!(replay(49, |t| (1, 0, Some(writes(t % 25 * MIB)))).is_empty());
    let mut monitor = Monitor::default();
    let start = Instant::now();
    for t in (0..=25).chain(35..=59) {
        let now = start + Duration::from_secs(t);
        assert!(
            monitor
                .observe(now, 1, t * 100, 100, Some(writes(t * MIB)), true)
                .is_none()
        );
    }
}
