//! macOS trajectory collection and optional native process resource monitoring.

use std::path::PathBuf;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::Duration;

use agentsight_sqlite_lifecycle::{LifecycleError, MaintenanceJob};
use agentsight_trajectory_collector::{
    CollectorConfig, TrajectoryMaintenancePolicy, TrajectoryStore, run_collector_loop,
};

use crate::config::{AgentsightConfig, StorageConfig};
use crate::database::{
    DatabaseAccess, DatabaseCoverage, DatabaseId, DatabaseManager, DatabaseManagerError,
    DatabaseRole, DatabaseSpec,
};

/// Run the trajectory collector loop on macOS.
///
/// Opens (or creates) the trajectory SQLite DB through the local process registry,
/// starts its maintenance job, then collects until Ctrl+C.
///
/// Logging is initialized here because the collector reports per-file scan
/// failures through `log::warn!`; without a logger installed those failures
/// are dropped and a stalled collector looks identical to an idle one.
pub fn run_local_trace(verbose: bool, config: AgentsightConfig) {
    crate::config::init_logging(verbose, None);

    let db_path = config.storage.trajectory_path();
    if let Some(parent) = db_path.parent()
        && let Err(error) = std::fs::create_dir_all(parent)
    {
        eprintln!("Failed to create trajectory database directory {parent:?}: {error}");
        std::process::exit(1);
    }

    let manager = match DatabaseManager::new(
        DatabaseRole::LocalTrace,
        [
            DatabaseSpec::new(
                DatabaseId::GenAi,
                config.storage.genai_path(),
                DatabaseAccess::ReadWrite,
                DatabaseCoverage::Partial,
            ),
            DatabaseSpec::new(
                DatabaseId::Trajectories,
                &db_path,
                DatabaseAccess::ReadWrite,
                DatabaseCoverage::Partial,
            ),
        ],
    ) {
        Ok(manager) => manager,
        Err(error) => {
            eprintln!("Failed to register trajectory database: {error}");
            std::process::exit(1);
        }
    };

    let store =
        match manager.open_read_write(DatabaseId::Trajectories, TrajectoryStore::new_with_path) {
            Ok(store) => Arc::new(store),
            Err(error) => {
                eprintln!("Failed to open trajectory store at {db_path:?}: {error}");
                std::process::exit(1);
            }
        };

    let collector_config = build_collector_config(&config);

    let mut jobs = match trajectory_maintenance_jobs(
        &manager,
        &config.storage,
        config.config_path.clone(),
        Arc::clone(&store),
    ) {
        Ok(jobs) => jobs,
        Err(error) => {
            eprintln!("Failed to configure trajectory maintenance: {error}");
            std::process::exit(1);
        }
    };
    #[cfg(target_os = "macos")]
    let resources =
        if config.features.resource_sampling_enabled && config.features.sqlite_storage_enabled {
            let store = match manager.open_read_write(DatabaseId::GenAi, |path| {
                super::resources::GenAISqliteStore::open(path, true)
            }) {
                Ok(store) => Arc::new(store),
                Err(error) => {
                    eprintln!("Failed to open resource store: {error}");
                    std::process::exit(1);
                }
            };
            let policy = config.storage.genai;
            if policy.check_interval_secs != 0 {
                let db = Arc::clone(&store);
                let budget = crate::storage_budget::StorageBudget::new(
                    config.config_path.clone(),
                    &config.storage,
                );
                let job = manager.maintenance_job(
                    DatabaseId::GenAi,
                    Duration::from_secs(policy.check_interval_secs),
                    move || {
                        db.maintain(
                            policy.retention_days,
                            budget.effective_limit_mb(DatabaseId::GenAi, policy.max_db_size_mb),
                        )
                        .map_err(|e| LifecycleError::MaintenanceJobFailed(e.to_string()))
                    },
                );
                match job {
                    Ok(job) => jobs.push(job),
                    Err(e) => {
                        eprintln!("Failed to schedule resource maintenance: {e}");
                        std::process::exit(1);
                    }
                }
            }
            Some(store)
        } else {
            None
        };
    if let Err(error) = manager.start_maintenance(jobs) {
        eprintln!("Failed to start trajectory maintenance: {error}");
        std::process::exit(1);
    }

    let stop = Arc::new(AtomicBool::new(true));
    let stop_clone = Arc::clone(&stop);

    if let Err(error) = ctrlc::set_handler(move || {
        println!("\nShutting down trajectory collector...");
        stop_clone.store(false, Ordering::SeqCst);
    }) {
        log::warn!("Could not install the Ctrl+C handler: {error}");
    }

    println!("Trajectory collector running. Press Ctrl+C to stop.");
    #[cfg(target_os = "macos")]
    let worker = resources.map(|db| {
        let running = Arc::clone(&stop);
        std::thread::spawn(move || {
            super::resources::collect(
                db,
                config.cmdline_rules,
                config.features.auto_file_diagnosis,
                running,
            )
        })
    });
    run_collector_loop(store, &collector_config, &stop);
    #[cfg(target_os = "macos")]
    if let Some(thread) = worker {
        stop.store(false, Ordering::Release);
        if thread.join().is_err() {
            log::error!("Resource sampler failed during collection");
        }
    }

    if let Err(error) = manager.stop_maintenance() {
        log::warn!("Trajectory maintenance worker shutdown failed: {error}");
    }
}

fn build_collector_config(config: &AgentsightConfig) -> CollectorConfig {
    CollectorConfig {
        scan_interval_secs: config.features.trajectory_scan_interval_secs,
        scan_dirs: config
            .features
            .trajectory_scan_dirs
            .as_ref()
            .map(|dirs| dirs.iter().map(PathBuf::from).collect())
            .or_else(crate::local::server::local_trajectory_scan_dirs),
        maintenance: TrajectoryMaintenancePolicy {
            retention_days: config.storage.trajectories.retention_days,
            max_db_size_mb: config.storage.trajectories.max_db_size_mb,
        },
    }
}

fn trajectory_maintenance_jobs(
    manager: &DatabaseManager,
    storage_config: &StorageConfig,
    config_path: Option<PathBuf>,
    store: Arc<TrajectoryStore>,
) -> Result<Vec<Box<dyn MaintenanceJob>>, DatabaseManagerError> {
    let policy = storage_config.trajectories;
    if policy.check_interval_secs == 0 {
        return Ok(Vec::new());
    }

    let budget = Arc::new(crate::storage_budget::StorageBudget::new(
        config_path,
        storage_config,
    ));
    let job = manager.maintenance_job(
        DatabaseId::Trajectories,
        Duration::from_secs(policy.check_interval_secs),
        move || {
            let maintenance_policy = TrajectoryMaintenancePolicy {
                retention_days: policy.retention_days,
                max_db_size_mb: budget
                    .effective_limit_mb(DatabaseId::Trajectories, policy.max_db_size_mb),
            };
            store
                .maintain(maintenance_policy)
                .map(|_| ())
                .map_err(|error| LifecycleError::MaintenanceJobFailed(error.to_string()))
        },
    )?;
    Ok(vec![job])
}

#[cfg(test)]
mod tests {
    use super::*;

    fn test_path(name: &str) -> std::path::PathBuf {
        std::env::temp_dir().join(format!(
            "agentsight-local-trace-{name}-{}.db",
            std::process::id()
        ))
    }

    #[test]
    fn trajectory_schedule_registers_only_trajectory() {
        let path = test_path("scheduled");
        let manager = DatabaseManager::new(
            DatabaseRole::LocalTrace,
            [DatabaseSpec::new(
                DatabaseId::Trajectories,
                &path,
                DatabaseAccess::ReadWrite,
                DatabaseCoverage::Full,
            )],
        )
        .unwrap();
        let store = Arc::new(TrajectoryStore::new_with_path(&path).unwrap());
        let config = StorageConfig::default();

        let jobs =
            trajectory_maintenance_jobs(&manager, &config, None, Arc::clone(&store)).unwrap();

        assert_eq!(jobs.len(), 1);
        assert_eq!(jobs[0].id(), DatabaseId::Trajectories.as_str());
        assert_eq!(
            jobs[0].interval(),
            Duration::from_secs(config.trajectories.check_interval_secs)
        );
        drop(jobs);
        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn trajectory_schedule_skips_zero_interval() {
        let path = test_path("zero-interval");
        let manager = DatabaseManager::new(
            DatabaseRole::LocalTrace,
            [DatabaseSpec::new(
                DatabaseId::Trajectories,
                &path,
                DatabaseAccess::ReadWrite,
                DatabaseCoverage::Full,
            )],
        )
        .unwrap();
        let store = Arc::new(TrajectoryStore::new_with_path(&path).unwrap());
        let mut config = StorageConfig::default();
        config.trajectories.check_interval_secs = 0;

        let jobs =
            trajectory_maintenance_jobs(&manager, &config, None, Arc::clone(&store)).unwrap();

        assert!(jobs.is_empty());
        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn local_trace_collects_gemini_by_default_and_honors_explicit_scan_dirs() {
        const CHILD_ENV: &str = "ANOLISA_LOCAL_TRACE_GEMINI_CHILD";
        if std::env::var_os(CHILD_ENV).is_none() {
            let home = tempfile::tempdir().unwrap();
            let result = std::process::Command::new(std::env::current_exe().unwrap())
                .args([
                    "--exact",
                    "local::trace::tests::local_trace_collects_gemini_by_default_and_honors_explicit_scan_dirs",
                    "--nocapture",
                ])
                .env(CHILD_ENV, "1")
                .env("HOME", home.path())
                .env_remove("QWEN_RUNTIME_DIR")
                .env_remove("QWEN_HOME")
                .output()
                .unwrap();
            assert!(
                result.status.success(),
                "{}\n{}",
                String::from_utf8_lossy(&result.stdout),
                String::from_utf8_lossy(&result.stderr)
            );
            return;
        }

        let home = dirs::home_dir().unwrap();
        let gemini_project = home.join(".gemini/tmp/sample");
        let gemini_chats = gemini_project.join("chats");
        let gemini_bin = home.join(".gemini/tmp/bin");
        let codex_sessions = home.join(".codex/sessions");
        std::fs::create_dir_all(&gemini_chats).unwrap();
        std::fs::create_dir_all(&gemini_bin).unwrap();
        std::fs::create_dir_all(&codex_sessions).unwrap();

        std::fs::write(gemini_project.join(".project_root"), "/tmp/demo-project\n").unwrap();
        std::fs::write(
            gemini_chats.join("session-example.jsonl"),
            concat!(
                "{\"sessionId\":\"example\",\"projectHash\":\"sample\"}\n",
                "{\"id\":\"u\",\"type\":\"user\",\"content\":\"What is two plus two?\"}\n",
                "{\"id\":\"a\",\"type\":\"gemini\",\"content\":\"Four.\"}\n",
            ),
        )
        .unwrap();
        std::fs::write(
            gemini_chats.join("session-legacy.json"),
            serde_json::json!({
                "sessionId": "legacy",
                "projectHash": "sample",
                "messages": [
                    {"id": "u1", "type": "user", "content": "Legacy question"},
                    {"id": "a1", "type": "gemini", "content": "Legacy answer"}
                ]
            })
            .to_string(),
        )
        .unwrap();
        // Sibling runtime directories under ~/.gemini/tmp without a chats/ child
        // must not be collected as sessions.
        std::fs::write(
            gemini_bin.join("ignored.jsonl"),
            "{\"sessionId\":\"ignored\",\"projectHash\":\"bin\"}\n",
        )
        .unwrap();
        std::fs::write(
            codex_sessions.join("rollout-control.jsonl"),
            concat!(
                "{\"type\":\"session_meta\",\"payload\":{\"id\":\"control\"}}\n",
                "{\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"Say hello.\"}}\n",
                "{\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"Hello.\"}]}}\n",
            ),
        )
        .unwrap();

        // 1. Default discovery (trajectory_scan_dirs = None) collects both Gemini CLI and Codex.
        let default_db = home.join("default-trajectories.db");
        let default_store = TrajectoryStore::new_with_path(&default_db).unwrap();
        let default_collector = build_collector_config(&AgentsightConfig::default());
        agentsight_trajectory_collector::scan_once(&default_store, &default_collector);

        let mut rows: Vec<(String, String, i64)> = default_store
            .list_summaries(None, None, None, 16)
            .unwrap()
            .into_iter()
            .map(|row| (row.source, row.project, row.num_steps))
            .collect();
        rows.sort();
        assert_eq!(
            rows,
            vec![
                ("codex".to_string(), "(default)".to_string(), 2),
                ("gemini-cli".to_string(), "demo-project".to_string(), 2),
                ("gemini-cli".to_string(), "demo-project".to_string(), 2),
            ]
        );

        // 2. Explicit trajectory_scan_dirs overrides default discovery without falling back.
        let override_db = home.join("override-trajectories.db");
        let override_store = TrajectoryStore::new_with_path(&override_db).unwrap();
        let mut explicit_config = AgentsightConfig::default();
        explicit_config.features.trajectory_scan_dirs =
            Some(vec![codex_sessions.to_string_lossy().into_owned()]);
        let override_collector = build_collector_config(&explicit_config);
        agentsight_trajectory_collector::scan_once(&override_store, &override_collector);

        let override_rows: Vec<(String, i64)> = override_store
            .list_summaries(None, None, None, 16)
            .unwrap()
            .into_iter()
            .map(|row| (row.source, row.num_steps))
            .collect();
        assert_eq!(override_rows, vec![("codex".to_string(), 2)]);
    }
}
