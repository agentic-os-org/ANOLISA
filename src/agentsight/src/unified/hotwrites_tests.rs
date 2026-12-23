//! Privileged end-to-end check for the automatic write diagnostic.

use std::collections::HashMap;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, RwLock};
use std::time::Duration;

use super::AgentSight;
use crate::storage::sqlite::GenAISqliteStore;

#[test]
#[ignore = "requires Linux VFS probes and a disk-backed TMPDIR, writes up to 120 MiB"]
fn sustained_rewrites_locate_a_short_lived_log() {
    let dir = tempfile::tempdir().unwrap();
    let log = dir.path().join("rewrite.log");
    let pid = std::process::id();
    let store = Arc::new(
        GenAISqliteStore::new_with_path(
            std::path::Path::new(":memory:"),
            crate::config::PeriodicStoragePolicy::default(),
        )
        .unwrap(),
    );
    let targets = Arc::new(RwLock::new(HashMap::from([(pid, "test".into())])));
    let running = Arc::new(AtomicBool::new(true));
    let handle = AgentSight::start_resource_sampler_if_enabled(
        true,
        true,
        Some(&store),
        targets,
        Arc::clone(&running),
    )
    .unwrap();
    let data = vec![0; 2 << 20];
    let mut report = serde_json::Value::Null;
    for _ in 0..60 {
        std::fs::write(&log, &data).unwrap();
        std::thread::sleep(Duration::from_secs(1));
        let rows = store
            .resource_anomalies(0, i64::MAX, Some(pid as i32), None, 10)
            .unwrap();
        if let Some(result) = rows.iter().find_map(|row| row.get("file_diagnosis"))
            && result["status"] != "pending"
        {
            report = result.clone();
            break;
        }
    }
    running.store(false, Ordering::SeqCst);
    handle.join().unwrap();
    let first = &report["top_files"][0];
    assert_eq!(first["basename"], "rewrite.log", "{report}");
    assert!(first["empty_starts"].as_u64().unwrap() >= 2);
    assert_eq!(
        first["written_bytes"],
        first["write_calls"].as_u64().unwrap() * data.len() as u64
    );
}
