//! Bound the lifetime and concurrency of on-demand file diagnostics.

use std::collections::HashMap;
use std::sync::Arc;
use std::sync::atomic::AtomicBool;
use std::thread::JoinHandle;
use std::time::{Duration, Instant};

use serde_json::{Value, json};

use super::{GenAISqliteStore, ResourceSample};

/// The orchestrator supplies the Linux probe without coupling health to capture.
pub(crate) type Diagnose = fn(u32, u64, &AtomicBool) -> anyhow::Result<Value>;

const CONCURRENCY: usize = 2;
const COOLDOWN: Duration = Duration::from_secs(60);

#[derive(Default)]
pub(super) struct Diagnostics {
    workers: Vec<JoinHandle<()>>,
    recent: HashMap<(i32, u64), (Instant, i64)>,
}

impl Diagnostics {
    pub(super) fn schedule(
        &mut self,
        sample: &ResourceSample,
        finding: &Value,
        store: &Arc<GenAISqliteStore>,
        running: &Arc<AtomicBool>,
        diagnose: Diagnose,
    ) {
        let pid = sample.pid;
        let timestamp = sample.timestamp_ns;
        let Some(start) = finding["process_start_ticks"].as_u64() else {
            return;
        };
        let now = Instant::now();
        self.recent
            .retain(|_, (t, _)| now.duration_since(*t) < COOLDOWN);
        for handle in self.workers.extract_if(.., |worker| worker.is_finished()) {
            Self::join_worker(handle);
        }
        let record = {
            let store = Arc::clone(store);
            let original = finding.to_string();
            move |result: Value| {
                if let Err(error) = store.finish_file_diagnosis(pid, timestamp, &original, &result)
                {
                    log::warn!("File diagnosis for pid={pid} at {timestamp} not saved: {error}");
                }
            }
        };
        if let Some((_, previous)) = self.recent.get(&(pid, start)) {
            record(json!({"status":"cooldown", "trigger_ns":previous}));
            return;
        }
        if self.workers.len() >= CONCURRENCY {
            record(json!({"status":"busy"}));
            return;
        }
        let running = Arc::clone(running);
        let save = record.clone();
        let worker = std::thread::Builder::new()
            .name(format!("hotwrites-{pid}"))
            .spawn(move || {
                let result = diagnose(pid as u32, start, &running).unwrap_or_else(|error| {
                    log::warn!("File diagnosis unavailable for pid={pid}: {error:#}");
                    json!({"status":"unavailable"})
                });
                save(result);
            });
        match worker {
            Ok(handle) => {
                self.workers.push(handle);
                self.recent.insert((pid, start), (now, timestamp));
            }
            Err(error) => {
                log::warn!("Failed to start file diagnosis for pid={pid}: {error}");
                record(json!({"status":"unavailable"}));
            }
        }
    }

    pub(super) fn join(self) {
        for handle in self.workers {
            Self::join_worker(handle);
        }
    }

    fn join_worker(handle: JoinHandle<()>) {
        if handle.join().is_err() {
            log::warn!("File diagnosis worker panicked");
        }
    }
}

#[cfg(target_os = "linux")]
#[cfg(test)]
mod tests {
    #[cfg(feature = "server")]
    #[test]
    fn limits_concurrency_and_cools_down_only_the_same_process() {
        use super::*;
        use std::sync::atomic::Ordering;

        let store = Arc::new(
            GenAISqliteStore::new_with_path(
                std::path::Path::new(":memory:"),
                crate::config::PeriodicStoragePolicy::default(),
            )
            .unwrap(),
        );
        let running = Arc::new(AtomicBool::new(true));
        let mut jobs = Diagnostics::default();
        let schedule = |jobs: &mut Diagnostics, timestamp_ns, pid, start: u64, probe| {
            let sample = ResourceSample {
                timestamp_ns,
                pid,
                agent_name: None,
                cpu_percent: 0.0,
                memory_bytes: 0,
            };
            let finding = json!({"process_start_ticks":start, "events":[],
                                 "file_diagnosis":{"status":"pending"}});
            store
                .insert_resource_batch([(
                    &sample,
                    Some(&crate::storage::sqlite::ResourceDetails {
                        rollup: None,
                        process_start_ticks: start,
                        write_bps: None,
                        finding: Some(finding.clone()),
                    }),
                )])
                .unwrap();
            jobs.schedule(&sample, &finding, &store, &running, probe);
        };
        let wait: Diagnose = |_, _, flag| {
            while flag.load(Ordering::Relaxed) {
                std::thread::sleep(Duration::from_millis(1));
            }
            Ok(json!({"status":"cancelled"}))
        };
        schedule(&mut jobs, 1, 7, 100, wait);
        schedule(&mut jobs, 2, 7, 100, wait);
        schedule(&mut jobs, 3, 7, 101, wait);
        schedule(&mut jobs, 4, 8, 102, wait);
        running.store(false, Ordering::Relaxed);
        jobs.join();
        let mut jobs = Diagnostics::default();
        schedule(&mut jobs, 5, 9, 103, |_, _, _| {
            anyhow::bail!("attach denied")
        });
        jobs.join();
        let rows = store.resource_anomalies(0, 5, None, None, 10).unwrap();
        assert_eq!(rows[0]["file_diagnosis"]["status"], "unavailable");
        assert_eq!(rows[1]["file_diagnosis"]["status"], "busy");
        assert_eq!(rows[2]["file_diagnosis"]["status"], "cancelled");
        assert_eq!(
            rows[3]["file_diagnosis"],
            json!({"status":"cooldown","trigger_ns":1})
        );
        assert_eq!(rows[4]["file_diagnosis"]["status"], "cancelled");
    }
}
