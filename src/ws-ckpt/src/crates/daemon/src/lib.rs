pub mod backend_detect;
pub mod backends;
pub mod dispatcher;
pub mod fs_watcher;
mod guarded_checkpoint;
mod health_probe;
pub mod index_store;
pub mod listener;
mod lockfile;
pub mod ops_log;
mod recover_preview;
pub mod scheduler;
#[cfg(target_os = "linux")]
pub mod seccomp;
pub mod snapshot_mgr;
mod startup;
pub mod state;
mod util;
pub mod workspace_mgr;

use std::path::{Path, PathBuf};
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

    serve_daemon(
        state,
        lockfile_holder,
        &lockfile_path,
        || {
            #[cfg(target_os = "linux")]
            {
                seccomp::apply_seccomp_filter()
            }
            #[cfg(not(target_os = "linux"))]
            {
                Ok(())
            }
        },
        scheduler::start_scheduler,
        register_shutdown_signals,
    )
    .await
}

fn register_shutdown_signals() -> anyhow::Result<impl std::future::Future<Output = ()>> {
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

    Ok(async move {
        tokio::select! {
            _ = sigterm.recv() => info!("Received SIGTERM, shutting down..."),
            _ = sigint.recv() => info!("Received SIGINT, shutting down..."),
        }
    })
}

async fn serve_daemon<F, S, R, H>(
    state: Arc<state::DaemonState>,
    lockfile_holder: lockfile::LockfileHolder,
    lockfile_path: &Path,
    apply_seccomp: F,
    start_scheduler: S,
    register_shutdown: R,
) -> anyhow::Result<()>
where
    F: FnOnce() -> anyhow::Result<()>,
    S: FnOnce(Arc<state::DaemonState>),
    R: FnOnce() -> anyhow::Result<H>,
    H: std::future::Future<Output = ()>,
{
    // 8. Apply seccomp-bpf syscall filter (after bootstrap, before scheduler and listener).
    // Fail closed so the daemon never serves requests without syscall filtering.
    if let Err(e) = apply_seccomp().context(
        "Failed to apply seccomp filter; refusing to start daemon without syscall filtering",
    ) {
        tracing::error!("{:#}", e);
        drop(lockfile_holder);
        let _ = std::fs::remove_file(lockfile_path);
        return Err(e);
    }

    // 9. Register signal / shutdown handlers before starting background services
    let shutdown = match register_shutdown() {
        Ok(shutdown) => shutdown,
        Err(e) => {
            drop(lockfile_holder);
            let _ = std::fs::remove_file(lockfile_path);
            return Err(e);
        }
    };

    // 10. Start background scheduler
    start_scheduler(Arc::clone(&state));

    // 11. Create cancellation token
    let cancel = CancellationToken::new();

    // 12. Spawn listener
    let listener_cancel = cancel.clone();
    let listener_state = Arc::clone(&state);
    let listener_handle =
        tokio::spawn(async move { listener::run_listener(listener_state, listener_cancel).await });

    // A listener failure must stop the daemon as well as a shutdown signal.
    // Keep the result until after the normal state and lockfile cleanup.
    let listener_result = supervise_listener(listener_handle, cancel, shutdown).await;

    // 15. Flush all workspace index.json files
    info!("Flushing workspace indexes...");
    let all_ws = state.all_workspaces();
    for ws in &all_ws {
        let ws_guard = ws.read().await;
        let ws_dir = state.index_dir(&ws_guard.ws_id);
        if let Err(e) = tokio::fs::create_dir_all(&ws_dir).await {
            tracing::error!("Failed to create index directory {:?}: {}", ws_dir, e);
            continue;
        }
        if let Err(e) = index_store::save(&ws_dir, &ws_guard.index).await {
            tracing::error!("Failed to save index for {}: {:#}", ws_guard.ws_id, e);
        }
    }

    // 16. Save final state
    if let Err(e) = state.save_manifest().await {
        tracing::error!("Failed to save final state.json: {:#}", e);
    }

    // 17. Remove lockfile (clean exit marker)
    drop(lockfile_holder);
    let _ = std::fs::remove_file(lockfile_path);

    info!("daemon shutdown complete");
    listener_result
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
}

#[cfg(test)]
mod startup_seccomp_tests {
    use std::sync::atomic::{AtomicBool, Ordering};
    use std::time::Duration;

    use super::*;

    fn test_state(dir: &Path, socket_path: PathBuf) -> Arc<state::DaemonState> {
        let state_dir = dir.join("state");
        std::fs::create_dir_all(&state_dir).unwrap();
        let config = DaemonConfig {
            socket_path,
            ..Default::default()
        };
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            dir.join("data"),
            dir.join("test.img"),
        ));
        Arc::new(state::DaemonState::new(config, backend, state_dir))
    }

    #[tokio::test]
    async fn seccomp_install_failure_aborts_before_scheduler_and_listener() {
        let dir = tempfile::tempdir().unwrap();
        let socket_path = dir.path().join("ws-ckpt.sock");
        let lockfile_path = dir.path().join(LOCKFILE_NAME);
        let lockfile_holder = lockfile::acquire(&lockfile_path).unwrap();
        let state = test_state(dir.path(), socket_path.clone());

        let scheduler_started = Arc::new(AtomicBool::new(false));
        let shutdown_registered = Arc::new(AtomicBool::new(false));
        let scheduler_flag = Arc::clone(&scheduler_started);
        let shutdown_flag = Arc::clone(&shutdown_registered);

        let result = tokio::time::timeout(
            Duration::from_secs(2),
            serve_daemon(
                state,
                lockfile_holder,
                &lockfile_path,
                || anyhow::bail!("simulated seccomp install error (ThreadSync)"),
                move |_| {
                    scheduler_flag.store(true, Ordering::SeqCst);
                },
                move || {
                    shutdown_flag.store(true, Ordering::SeqCst);
                    Ok(std::future::pending())
                },
            ),
        )
        .await
        .expect("seccomp failure should abort startup without waiting");

        let error = format!("{:#}", result.unwrap_err());
        assert!(error.contains("Failed to apply seccomp filter"), "{error}");
        assert!(
            error.contains("simulated seccomp install error (ThreadSync)"),
            "{error}"
        );
        assert!(
            !scheduler_started.load(Ordering::SeqCst),
            "scheduler must not start when seccomp filter installation fails"
        );
        assert!(
            !shutdown_registered.load(Ordering::SeqCst),
            "signal handlers must not register when seccomp filter installation fails"
        );
        assert!(
            !socket_path.exists(),
            "listener socket must not be created when seccomp filter installation fails"
        );
        assert!(
            tokio::net::UnixStream::connect(&socket_path).await.is_err(),
            "listener socket must never become ready on seccomp install failure"
        );
        assert!(
            !lockfile_path.exists(),
            "lockfile must be cleaned up on fail-closed seccomp startup error"
        );
        // Verify lockfile was released and can be cleanly re-acquired.
        let _reacquired = lockfile::acquire(&lockfile_path).unwrap();
    }

    #[tokio::test]
    async fn seccomp_install_success_starts_scheduler_and_listener_until_shutdown() {
        let dir = tempfile::tempdir().unwrap();
        let socket_path = dir.path().join("ws-ckpt.sock");
        let lockfile_path = dir.path().join(LOCKFILE_NAME);
        let lockfile_holder = lockfile::acquire(&lockfile_path).unwrap();
        let state = test_state(dir.path(), socket_path.clone());

        let scheduler_started = Arc::new(AtomicBool::new(false));
        let scheduler_flag = Arc::clone(&scheduler_started);
        let shutdown_notify = Arc::new(tokio::sync::Notify::new());
        let shutdown_wait = Arc::clone(&shutdown_notify);
        let lockfile_for_task = lockfile_path.clone();

        let daemon_task = tokio::spawn(async move {
            serve_daemon(
                state,
                lockfile_holder,
                &lockfile_for_task,
                || Ok(()),
                move |_| {
                    scheduler_flag.store(true, Ordering::SeqCst);
                },
                move || Ok(async move { shutdown_wait.notified().await }),
            )
            .await
        });

        let client = tokio::time::timeout(Duration::from_secs(2), async {
            loop {
                if let Ok(stream) = tokio::net::UnixStream::connect(&socket_path).await {
                    break stream;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("listener socket should become ready when seccomp succeeds");

        assert!(scheduler_started.load(Ordering::SeqCst));
        assert!(lockfile_path.exists());

        drop(client);
        shutdown_notify.notify_one();

        tokio::time::timeout(Duration::from_secs(2), daemon_task)
            .await
            .expect("daemon should exit cleanly on shutdown")
            .expect("daemon task should not panic")
            .expect("daemon should shut down without error");

        assert!(!socket_path.exists());
        assert!(!lockfile_path.exists());
    }
}
