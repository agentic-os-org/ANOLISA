//! Regressions for independent manifest refresh during sustained FUSE writes.

use std::sync::{
    Arc,
    atomic::{AtomicBool, Ordering},
    mpsc,
};
use std::time::{Duration, Instant};

use parking_lot::RwLock;
use skillfs_core::store::SkillStore;

use super::{SyncEvent, spawn_sync_worker};

#[test]
fn quiet_manifest_refreshes_while_another_manifest_is_written() {
    let source = tempfile::tempdir().expect("source tempdir");
    let quiet_path = source.path().join("quiet/SKILL.md");
    let busy_path = source.path().join("busy/SKILL.md");
    for path in [&quiet_path, &busy_path] {
        std::fs::create_dir_all(path.parent().expect("skill parent")).expect("skill dir");
    }
    std::fs::write(
        &quiet_path,
        "---\nname: quiet\ndescription: saved description\n---\nbody\n",
    )
    .expect("quiet manifest");
    let store = Arc::new(RwLock::new(SkillStore::new()));
    let (tx, rx) = mpsc::channel();
    tx.send(SyncEvent::Reparse {
        skill_name: "quiet".into(),
        source_path: quiet_path,
        max_skill_size: skillfs_core::DEFAULT_MAX_SKILL_SIZE as u64,
    })
    .expect("quiet write event");

    let stopped = Arc::new(AtomicBool::new(false));
    let producer_stopped = stopped.clone();
    let producer_tx = tx.clone();
    let (started_tx, started_rx) = mpsc::channel();
    let producer = std::thread::spawn(move || {
        let mut started = Some(started_tx);
        while !producer_stopped.load(Ordering::Acquire) {
            std::fs::write(
                &busy_path,
                "---\nname: busy\ndescription: being edited\n---\nbody\n",
            )
            .expect("busy manifest");
            producer_tx
                .send(SyncEvent::Reparse {
                    skill_name: "busy".into(),
                    source_path: busy_path.clone(),
                    max_skill_size: skillfs_core::DEFAULT_MAX_SKILL_SIZE as u64,
                })
                .expect("busy write event");
            if let Some(started) = started.take() {
                started.send(()).expect("producer started");
            }
            std::thread::sleep(Duration::from_millis(1));
        }
    });
    started_rx.recv().expect("first busy write");
    let worker = spawn_sync_worker(rx, store.clone(), None, None);
    let deadline = Instant::now() + Duration::from_secs(1);
    let mut refreshed = false;
    while Instant::now() < deadline {
        if store.read().get("quiet").is_some() {
            refreshed = true;
            break;
        }
        std::thread::sleep(Duration::from_millis(5));
    }
    // Always stop and drain the actual worker before asserting, including Red.
    stopped.store(true, Ordering::Release);
    producer.join().expect("writer thread");
    drop(tx);
    worker.join().expect("sync worker");

    assert!(
        refreshed,
        "another source's writes starved the quiet manifest"
    );
    let guard = store.read();
    assert_eq!(
        guard
            .get("quiet")
            .expect("quiet entry")
            .metadata
            .description,
        "saved description"
    );
    assert_eq!(
        guard
            .get("busy")
            .expect("drained busy entry")
            .metadata
            .description,
        "being edited"
    );
}
