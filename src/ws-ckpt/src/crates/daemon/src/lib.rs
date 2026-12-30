pub mod backend_detect;
pub mod backends;
mod cleanup_plan;
pub mod dispatcher;
mod fork_recovery;
pub mod fs_watcher;
mod guarded_checkpoint;
mod health_probe;
pub mod index_store;
mod lineage;
pub mod listener;
mod lockfile;
pub mod ops_log;
mod pending_writes;
mod recover_preview;
pub mod scheduler;
#[cfg(target_os = "linux")]
pub mod seccomp;
pub mod snapshot_mgr;
mod startup;
pub mod state;
mod util;
mod workspace_actions;
pub mod workspace_mgr;
pub mod workspace_tree;

use std::path::PathBuf;
use std::sync::Arc;

use anyhow::Context;
use tokio::signal::unix::{signal, SignalKind};
use tokio_util::sync::CancellationToken;
use tracing::{info, warn};
use tracing_subscriber::EnvFilter;

use ws_ckpt_common::{DaemonConfig, DEFAULT_STATE_DIR, INDEXES_DIR, LOCKFILE_NAME};

pub async fn run_daemon(config: DaemonConfig) -> anyhow::Result<()> {
    // 0. Require root privileges
    if !nix::unistd::geteuid().is_root() {
        anyhow::bail!(
            "ws-ckpt daemon must be run as root (mount, losetup, btrfs commands require root privileges)"
        );
    }

    // 1. Initialize tracing
    tracing_subscriber::fmt()
        .with_env_filter(EnvFilter::new(&config.log_level))
        .init();

    info!("ws-ckpt daemon starting...");

    // 2. Create state_dir（fixed to DEFAULT_STATE_DIR）
    let state_dir = PathBuf::from(DEFAULT_STATE_DIR);
    tokio::fs::create_dir_all(&state_dir)
        .await
        .with_context(|| format!("Failed to create state directory: {:?}", state_dir))?;
    tokio::fs::create_dir_all(state_dir.join(INDEXES_DIR))
        .await
        .with_context(|| {
            format!(
                "Failed to create indexes directory: {:?}",
                state_dir.join(INDEXES_DIR)
            )
        })?;

    // 3. Lockfile crash detection
    let lockfile_path = state_dir.join(LOCKFILE_NAME);
    let lockfile_holder = lockfile::acquire(&lockfile_path)?;

    // 4. Resolve startup state (load state.json, create backend, bootstrap, rebuild)
    let state = startup::resolve_state(&config, &state_dir).await?;

    // 6. Save initial state
    if let Err(e) = state.save_manifest().await {
        warn!("Failed to save initial state.json: {:#}", e);
    }

    // 7. Re-establish symlinks lost during daemon restart
    util::ensure_symlinks(&state).await;

    // 8. Apply seccomp-bpf syscall filter (after bootstrap, before listener)
    #[cfg(target_os = "linux")]
    if let Err(e) = seccomp::apply_seccomp_filter() {
        tracing::warn!(
            "Failed to apply seccomp filter: {:#}. Continuing without syscall filtering.",
            e
        );
    }

    // 9. Create cancellation token
    let cancel = CancellationToken::new();

    // 10. Register signal handlers
    let mut sigterm = signal(SignalKind::terminate())?;
    let mut sigint = signal(SignalKind::interrupt())?;

    // SIGHUP no-op handler
    match signal(SignalKind::hangup()) {
        Ok(mut sighup) => {
            tokio::spawn(async move {
                loop {
                    sighup.recv().await;
                    tracing::info!(
                        "Received SIGHUP; no-op (use `systemctl reload ws-ckpt` or \
                         `ws-ckpt reload` to reload config)"
                    );
                }
            });
        }
        Err(e) => {
            tracing::warn!("Failed to install SIGHUP handler: {}", e);
        }
    }

    // 11. Start background scheduler after the fallible signal setup
    let scheduler_stop = scheduler::start_scheduler(state.clone());

    // 12. Spawn listener
    let listener_cancel = cancel.clone();
    let listener_state = Arc::clone(&state);
    let listener_handle =
        tokio::spawn(async move { listener::run_listener(listener_state, listener_cancel).await });

    // A listener failure must stop the daemon as well as a shutdown signal.
    // Keep the result until after the normal state and lockfile cleanup.
    let listener_result = supervise_listener(listener_handle, cancel, async {
        tokio::select! {
            _ = sigterm.recv() => info!("Received SIGTERM, shutting down..."),
            _ = sigint.recv() => info!("Received SIGINT, shutting down..."),
        }
    })
    .await;

    // The listener no longer accepts work. A cancelled handler may still
    // have an index, manifest, or policy write in the blocking pool.
    scheduler_stop.cancel();
    state.pending_writes.wait().await;

    // 15-17. Flush indexes, save final state, and release lockfile safely
    shutdown_daemon(&state, lockfile_holder).await;

    info!("daemon shutdown complete");
    listener_result
}

async fn shutdown_daemon(state: &state::DaemonState, lockfile_holder: lockfile::LockfileHolder) {
    info!("Flushing workspace indexes...");
    for ws in &state.all_workspaces() {
        let ws_guard = ws.read().await;
        if state.mutation_reserved(&ws_guard.ws_id) {
            continue;
        }
        let ws_dir = state.index_dir(&ws_guard.ws_id);
        if let Err(e) = tokio::fs::create_dir_all(&ws_dir).await {
            tracing::error!("Failed to create index directory {:?}: {}", ws_dir, e);
            continue;
        }
        if let Err(e) = index_store::save(&ws_dir, &ws_guard.index).await {
            tracing::error!("Failed to save index for {}: {:#}", ws_guard.ws_id, e);
        }
    }

    if let Err(e) = state.save_manifest().await {
        tracing::error!("Failed to save final state.json: {:#}", e);
    }

    // `LockfileHolder::drop` unlinks only if the path still points to our
    // exact locked `(st_dev, st_ino)` while holding `flock`; never issue a
    // second unguarded `remove_file` after drop.
    drop(lockfile_holder);
}

async fn supervise_listener<F>(
    mut listener: tokio::task::JoinHandle<anyhow::Result<()>>,
    cancel: CancellationToken,
    shutdown: F,
) -> anyhow::Result<()>
where
    F: std::future::Future<Output = ()>,
{
    tokio::select! {
        biased;
        result = &mut listener => {
            cancel.cancel();
            result.context("Listener task failed")??;
            anyhow::bail!("Listener exited unexpectedly")
        }
        _ = shutdown => {
            cancel.cancel();
            listener.await.context("Listener task failed during shutdown")??;
            Ok(())
        }
    }
}

#[cfg(test)]
mod listener_supervision_tests {
    use super::*;

    #[tokio::test]
    async fn shutdown_cancels_and_waits_for_listener() {
        let cancel = CancellationToken::new();
        let listener_cancel = cancel.clone();
        let listener = tokio::spawn(async move {
            listener_cancel.cancelled().await;
            Ok(())
        });
        supervise_listener(listener, cancel.clone(), async {})
            .await
            .unwrap();
        assert!(cancel.is_cancelled());
    }

    #[tokio::test]
    async fn listener_error_during_shutdown_is_not_lost() {
        let cancel = CancellationToken::new();
        let listener_cancel = cancel.clone();
        let listener = tokio::spawn(async move {
            listener_cancel.cancelled().await;
            anyhow::bail!("listener cleanup failed")
        });
        let error = supervise_listener(listener, cancel, async {})
            .await
            .unwrap_err();
        assert!(format!("{error:#}").contains("listener cleanup failed"));
    }

    #[tokio::test]
    async fn unexpected_listener_exit_and_panic_are_errors() {
        let listener = tokio::spawn(async { Ok(()) });
        let error = supervise_listener(listener, CancellationToken::new(), std::future::pending())
            .await
            .unwrap_err();
        assert!(error.to_string().contains("exited unexpectedly"));

        let listener = tokio::spawn(async { panic!("listener panicked") });
        let error = supervise_listener(listener, CancellationToken::new(), std::future::pending())
            .await
            .unwrap_err();
        assert!(format!("{error:#}").contains("listener panicked"));
    }

    #[tokio::test]
    async fn shutdown_flushes_only_unreserved_indexes_and_saves_the_manifest() {
        let root = tempfile::tempdir().unwrap();
        let state_dir = root.path().join("state");
        let lock_path = state_dir.join(LOCKFILE_NAME);
        let lock = lockfile::acquire(&lock_path).unwrap();
        let backend = Arc::new(backends::btrfs_loop::BtrfsLoopBackend::new(
            root.path().join("data"),
            root.path().join("loop.img"),
        ));
        let state = state::DaemonState::new(DaemonConfig::default(), backend, state_dir.clone());
        for id in ["ws-111111", "ws-222222"] {
            let path = root.path().join(id);
            state
                .register_workspace(
                    id.into(),
                    path.clone(),
                    ws_ckpt_common::SnapshotIndex::new(path),
                )
                .unwrap();
        }
        // Replay may already have removed this index. Shutdown must not recreate it.
        state
            .reserved_members
            .insert("ws-111111".into(), root.path().join("ws-111111"));

        shutdown_daemon(&state, lock).await;

        assert!(!state.index_dir("ws-111111").exists());
        let saved = index_store::load(&state.index_dir("ws-222222"))
            .await
            .unwrap();
        assert_eq!(saved.workspace_path, root.path().join("ws-222222"));
        let manifest = ws_ckpt_common::persist::load_state(&state_dir)
            .unwrap()
            .unwrap();
        assert_eq!(manifest.workspaces.len(), 2);
        assert!(!lock_path.exists());
    }

    #[tokio::test]
    async fn shutdown_daemon_preserves_replacement_lockfile_and_singleton_exclusion() {
        use std::os::unix::fs::MetadataExt;

        let root = tempfile::tempdir().unwrap();
        let state_dir = root.path().join("state");
        std::fs::create_dir_all(&state_dir).unwrap();
        let lock_path = state_dir.join(LOCKFILE_NAME);

        let first = lockfile::acquire(&lock_path).unwrap();

        // Simulate a replacement daemon.lock taking over the path before
        // `shutdown_daemon` flushes state and releases `first`.
        std::fs::remove_file(&lock_path).unwrap();
        let successor = lockfile::acquire(&lock_path).unwrap();
        let successor_meta = std::fs::symlink_metadata(&lock_path).unwrap();

        let data_root = root.path().join("data");
        std::fs::create_dir_all(&data_root).unwrap();
        let backend = Arc::new(backends::btrfs_loop::BtrfsLoopBackend::new(
            data_root.clone(),
            data_root.join("loop.img"),
        ));
        let daemon_state = state::DaemonState::new(
            DaemonConfig {
                mount_path: data_root.clone(),
                socket_path: state_dir.join("ws-ckpt.sock"),
                log_level: "info".to_string(),
                auto_cleanup: false,
                auto_cleanup_keep: ws_ckpt_common::CleanupRetention::Count(20),
                auto_cleanup_interval_secs: 86_400,
                health_check_interval_secs: 300,
                backend_type: "auto".to_string(),
                btrfs_mount: None,
                img_size: 30,
                img_max_percent: 40.0,
                min_free_bytes: 512 * 1024 * 1024,
                min_free_percent: 1.0,
            },
            backend,
            state_dir,
        );

        shutdown_daemon(&daemon_state, first).await;

        let after_meta = std::fs::symlink_metadata(&lock_path)
            .expect("replacement lockfile must survive full daemon shutdown");
        assert_eq!(
            (after_meta.dev(), after_meta.ino()),
            (successor_meta.dev(), successor_meta.ino())
        );
        let err = lockfile::acquire(&lock_path).unwrap_err();
        assert!(
            format!("{err:#}").contains("Another"),
            "singleton exclusion must remain active for successor lock, got: {err:#}"
        );
        drop(successor);
    }
}
