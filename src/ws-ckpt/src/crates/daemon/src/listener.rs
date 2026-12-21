use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::UnixListener;
use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;
use tracing::{error, info};

use crate::state::DaemonState;
use ws_ckpt_common::{
    decode_payload, encode_frame, ErrorCode, Request, Response, WsCkptError, MAX_FRAME_SIZE,
};

pub async fn run_listener(
    state: Arc<DaemonState>,
    cancel: CancellationToken,
) -> anyhow::Result<()> {
    let listener = bind_socket(&state.socket_path).await?;
    let mut join_set = JoinSet::new();
    let mut retry_delay = Duration::from_millis(50);

    loop {
        tokio::select! {
            result = listener.accept() => {
                match result {
                    Ok((stream, _addr)) => {
                        retry_delay = Duration::from_millis(50);
                        let state = Arc::clone(&state);
                        join_set.spawn(async move {
                            if let Err(e) = handle_connection(stream, state).await {
                                error!("Connection error: {:#}", e);
                            }
                        });
                    }
                    Err(e) => {
                        error!("Accept error: {}; retrying in {:?}", e, retry_delay);
                        // Resource exhaustion can persist until an existing connection
                        // closes. Back off without delaying a shutdown request.
                        if !wait_before_retry(retry_delay, &cancel).await {
                            break;
                        }
                        retry_delay = (retry_delay * 2).min(Duration::from_secs(1));
                    }
                }
            }
            _ = cancel.cancelled() => {
                info!("Listener received cancellation signal");
                break;
            }
        }

        // Join finished tasks even when accepts fail, so their handles do not
        // accumulate while waiting for resources to become available.
        while join_set.try_join_next().is_some() {}
    }

    info!("Waiting for in-flight connections to complete...");
    if !drain_connections(&mut join_set, Duration::from_secs(10)).await {
        error!("Timed out waiting for in-flight connections; aborting remaining tasks");
    }

    remove_socket_if_socket(&state.socket_path);
    info!("Listener shut down");
    Ok(())
}

/// Drain accepted connections, aborting and joining them if graceful shutdown
/// exceeds its deadline. Joining after abort is required before the daemon
/// persists its final state; otherwise a handler can still be unwinding while
/// shutdown writes the same workspace indexes.
async fn drain_connections(join_set: &mut JoinSet<()>, timeout: Duration) -> bool {
    let drain = async { while join_set.join_next().await.is_some() {} };
    if tokio::time::timeout(timeout, drain).await.is_ok() {
        return true;
    }

    join_set.abort_all();
    while join_set.join_next().await.is_some() {}
    false
}

async fn wait_before_retry(delay: Duration, cancel: &CancellationToken) -> bool {
    tokio::select! {
        _ = tokio::time::sleep(delay) => true,
        _ = cancel.cancelled() => false,
    }
}

fn remove_stale_socket(socket_path: &Path) -> anyhow::Result<()> {
    use std::os::unix::fs::FileTypeExt;

    match std::fs::symlink_metadata(socket_path) {
        Ok(meta) => {
            if !meta.file_type().is_socket() {
                anyhow::bail!(
                    "Failed to bind Unix socket {:?}: path exists and is not a Unix socket",
                    socket_path
                );
            }
            std::fs::remove_file(socket_path)
                .with_context(|| format!("Failed to remove stale Unix socket {:?}", socket_path))?;
            Ok(())
        }
        Err(e) if e.kind() == std::io::ErrorKind::NotFound => Ok(()),
        Err(e) => Err(e).with_context(|| {
            format!(
                "Failed to bind Unix socket {:?}: failed to inspect existing path",
                socket_path
            )
        }),
    }
}

fn remove_socket_if_socket(socket_path: &Path) {
    use std::os::unix::fs::FileTypeExt;

    if let Ok(meta) = std::fs::symlink_metadata(socket_path) {
        if meta.file_type().is_socket() {
            let _ = std::fs::remove_file(socket_path);
        }
    }
}

async fn bind_socket(socket_path: &Path) -> anyhow::Result<UnixListener> {
    // 1. Clean up residual Unix socket file without unlinking non-socket paths
    remove_stale_socket(socket_path)?;

    // 2. Ensure socket parent directory exists
    if let Some(parent) = socket_path.parent() {
        tokio::fs::create_dir_all(parent).await.with_context(|| {
            format!(
                "Failed to create parent directory for socket {:?}",
                socket_path
            )
        })?;
    }

    // 3. Bind the Unix listener
    let listener = UnixListener::bind(socket_path)
        .with_context(|| format!("Failed to bind Unix socket {:?}", socket_path))?;

    // 4. Set socket permissions to 0o666
    use std::os::unix::fs::PermissionsExt;
    if let Err(e) = std::fs::set_permissions(socket_path, std::fs::Permissions::from_mode(0o666)) {
        remove_socket_if_socket(socket_path);
        return Err(e)
            .with_context(|| format!("Failed to set socket permissions for {:?}", socket_path));
    }
    info!("Listening on {:?}", socket_path);
    Ok(listener)
}

#[cfg(test)]
mod listener_startup_tests {
    use super::*;

    fn test_state(dir: &Path, socket_path: std::path::PathBuf) -> Arc<DaemonState> {
        let config = ws_ckpt_common::DaemonConfig {
            socket_path,
            ..Default::default()
        };
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            dir.join("data"),
            dir.join("test.img"),
        ));
        Arc::new(DaemonState::new(config, backend, dir.join("state")))
    }

    #[tokio::test]
    async fn bind_failures_propagate_without_waiting_for_shutdown() {
        let dir = tempfile::tempdir().unwrap();
        let occupied = dir.path().join("occupied.sock");
        std::fs::create_dir(&occupied).unwrap();
        let too_long = dir.path().join("s".repeat(120));

        for path in [occupied.clone(), too_long] {
            let cancel = CancellationToken::new();
            let state = test_state(dir.path(), path.clone());
            let task = tokio::spawn(run_listener(state, cancel.clone()));
            let result = tokio::time::timeout(
                Duration::from_secs(2),
                crate::supervise_listener(task, cancel.clone(), std::future::pending()),
            )
            .await
            .expect("listener failure should stop supervision");
            let error = format!("{:#}", result.unwrap_err());
            assert!(error.contains("Failed to bind Unix socket"), "{error}");
            assert!(error.contains(path.to_str().unwrap()), "{error}");
            assert!(cancel.is_cancelled());
        }
        assert!(occupied.is_dir());
    }

    #[tokio::test]
    async fn valid_socket_accepts_connections() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws.sock");
        let cancel = CancellationToken::new();
        let listener = tokio::spawn(run_listener(
            test_state(dir.path(), path.clone()),
            cancel.clone(),
        ));
        let client = tokio::time::timeout(Duration::from_secs(2), async {
            loop {
                if let Ok(client) = tokio::net::UnixStream::connect(&path).await {
                    break client;
                }
                tokio::time::sleep(Duration::from_millis(10)).await;
            }
        })
        .await
        .expect("socket should become available");
        drop(client);
        cancel.cancel();
        tokio::time::timeout(Duration::from_secs(2), listener)
            .await
            .expect("listener should stop")
            .unwrap()
            .unwrap();
        assert!(!path.exists());
    }

    #[tokio::test(start_paused = true)]
    async fn retry_wait_is_delayed_and_can_be_cancelled() {
        let cancel = CancellationToken::new();
        let task_cancel = cancel.clone();
        let retry =
            tokio::spawn(
                async move { wait_before_retry(Duration::from_secs(1), &task_cancel).await },
            );
        tokio::task::yield_now().await;
        assert!(!retry.is_finished());
        cancel.cancel();
        assert!(!retry.await.unwrap());

        let cancel = CancellationToken::new();
        let retry =
            tokio::spawn(async move { wait_before_retry(Duration::from_secs(1), &cancel).await });
        tokio::task::yield_now().await;
        tokio::time::advance(Duration::from_secs(1)).await;
        assert!(retry.await.unwrap());
    }

    #[tokio::test(start_paused = true)]
    async fn timed_out_connection_drain_aborts_and_joins_every_task() {
        use std::sync::atomic::{AtomicBool, Ordering};

        struct DropSignal(Arc<AtomicBool>);
        impl Drop for DropSignal {
            fn drop(&mut self) {
                self.0.store(true, Ordering::SeqCst);
            }
        }

        let dropped = Arc::new(AtomicBool::new(false));
        let task_dropped = Arc::clone(&dropped);
        let mut join_set = JoinSet::new();
        join_set.spawn(async move {
            let _signal = DropSignal(task_dropped);
            std::future::pending::<()>().await;
        });
        tokio::task::yield_now().await;

        let graceful = drain_connections(&mut join_set, Duration::from_secs(1)).await;

        assert!(!graceful, "the pending handler must exceed the deadline");
        assert!(
            dropped.load(Ordering::SeqCst),
            "aborted handler must be dropped"
        );
        assert!(join_set.is_empty(), "aborted handler must be joined");
    }

    #[tokio::test]
    async fn bind_socket_refuses_to_remove_existing_regular_file() {
        let dir = tempfile::tempdir().unwrap();
        let regular = dir.path().join("important.sock");
        std::fs::write(&regular, b"do-not-delete").unwrap();

        let err = bind_socket(&regular)
            .await
            .expect_err("regular file at socket path must not be unlinked");
        let msg = format!("{err:#}");
        assert!(msg.contains("not a Unix socket"), "{msg}");
        assert_eq!(std::fs::read(&regular).unwrap(), b"do-not-delete");
    }

    #[tokio::test]
    async fn bind_socket_refuses_to_remove_symlink() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("target.txt");
        std::fs::write(&target, b"keep").unwrap();
        let link = dir.path().join("ws.sock");
        std::os::unix::fs::symlink(&target, &link).unwrap();

        let err = bind_socket(&link)
            .await
            .expect_err("symlink at socket path must not be unlinked");
        let msg = format!("{err:#}");
        assert!(msg.contains("not a Unix socket"), "{msg}");
        assert!(std::fs::symlink_metadata(&link)
            .unwrap()
            .file_type()
            .is_symlink());
        assert_eq!(std::fs::read(&target).unwrap(), b"keep");
    }

    #[tokio::test]
    async fn bind_socket_replaces_stale_unix_socket() {
        let dir = tempfile::tempdir().unwrap();
        let sock = dir.path().join("stale.sock");
        let stale = UnixListener::bind(&sock).unwrap();
        drop(stale);
        assert!(sock.exists());

        let listener = bind_socket(&sock)
            .await
            .expect("stale Unix socket should be replaced");
        drop(listener);
        remove_socket_if_socket(&sock);
        assert!(!sock.exists());
    }
}

async fn handle_connection(
    mut stream: tokio::net::UnixStream,
    state: Arc<DaemonState>,
) -> anyhow::Result<()> {
    // Read 4-byte LE length
    let len = stream
        .read_u32_le()
        .await
        .context("Failed to read frame length")?;

    // Validate frame size
    if len > MAX_FRAME_SIZE {
        let err_resp = Response::Error {
            code: ErrorCode::InternalError,
            message: format!("Frame too large: {} bytes (max {})", len, MAX_FRAME_SIZE),
        };
        let frame = encode_frame(&err_resp)?;
        stream.write_all(&frame).await?;
        anyhow::bail!("Frame too large: {} bytes", len);
    }

    // Read payload
    let mut payload = vec![0u8; len as usize];
    stream
        .read_exact(&mut payload)
        .await
        .context("Failed to read frame payload")?;

    // Decode request
    let request: Request = decode_payload(&payload).context("Failed to decode request")?;

    let peer_cred = stream.peer_cred().ok();
    let agent_name = peer_cred
        .as_ref()
        .and_then(|cred| cred.pid().map(|p| p as u32))
        .map(crate::ops_log::detect_agent_name)
        .unwrap_or_else(|| "user".to_string());
    let ops_name = crate::ops_log::ops_name_from_request(&request);

    // Dispatch
    let context = crate::dispatcher::DispatchContext::new(peer_cred.map(|cred| cred.uid()));
    let mut response = crate::dispatcher::dispatch_with_context(&state, request, context).await;

    let frame = match encode_frame(&response) {
        Err(err @ WsCkptError::FrameTooLarge { .. }) => {
            let advice = if matches!(response, Response::ListOk { .. }) {
                "; use list --limit <N> and the returned cursor; use status for snapshot counts"
            } else {
                ""
            };
            response = Response::Error {
                code: ErrorCode::InternalError,
                message: format!("{err}{advice}"),
            };
            encode_frame(&response)?
        }
        result => result.context("Failed to encode response")?,
    };

    if let Some(name) = ops_name {
        crate::ops_log::log_operation(name, &agent_name, &response);
    }

    // Encode and write response
    stream
        .write_all(&frame)
        .await
        .context("Failed to write response")?;

    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use ws_ckpt_common::{DaemonConfig, SnapshotIndex, SnapshotMeta};

    async fn exchange(state: &Arc<DaemonState>, request: Request) -> Response {
        // Exercise the real connection handler without a daemon or background task.
        let (mut client, server) = tokio::net::UnixStream::pair().unwrap();
        let client_io = async {
            client
                .write_all(&encode_frame(&request).unwrap())
                .await
                .unwrap();
            let len = client.read_u32_le().await.unwrap();
            assert!(len <= MAX_FRAME_SIZE);
            let mut payload = vec![0; len as usize];
            client.read_exact(&mut payload).await.unwrap();
            decode_payload(&payload).unwrap()
        };
        tokio::time::timeout(Duration::from_secs(30), async {
            let (server, response) =
                tokio::join!(handle_connection(server, state.clone()), client_io);
            server.unwrap();
            response
        })
        .await
        .expect("IPC round trip timed out")
    }

    #[tokio::test]
    async fn list_above_frame_limit_remains_manageable() {
        let temp = tempfile::tempdir().unwrap();
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("data"),
            temp.path().join("test.img"),
        ));
        let state = Arc::new(DaemonState::new(
            DaemonConfig::default(),
            backend,
            temp.path().join("state"),
        ));
        let created_at = chrono::Utc::now();
        for (ws_id, count) in [("ws-a", 100_000), ("ws-b", 2)] {
            let subvol = state.backend.data_root().join(ws_id);
            std::fs::create_dir_all(&subvol).unwrap();
            let path = temp.path().join(ws_id);
            std::os::unix::fs::symlink(subvol, &path).unwrap();
            let mut index = SnapshotIndex::new(path.clone());
            for i in (0..count).rev() {
                index.snapshots.insert(
                    format!("s-{i:06}"),
                    SnapshotMeta {
                        message: Some("x".repeat(128)),
                        metadata: None,
                        pinned: false,
                        created_at,
                        missing: false,
                        parent_id: None,
                        child_ids: vec![],
                    },
                );
            }
            state.register_workspace(ws_id.into(), path, index).unwrap();
        }

        for workspace in [Some("ws-a".to_string()), None] {
            let response = exchange(
                &state,
                Request::List {
                    workspace: workspace.clone(),
                    format: None,
                },
            )
            .await;
            assert!(matches!(response, Response::Error { message, .. }
                if message.contains("frame too large") && message.contains("--limit")));

            let first = exchange(
                &state,
                Request::ListPage {
                    orphans_only: false,
                    workspace: workspace.clone(),
                    limit: 2,
                    cursor: None,
                },
            )
            .await;
            let Response::ListPageOk {
                snapshots,
                next_cursor,
            } = first
            else {
                panic!("expected first page")
            };
            let mut ids = snapshots
                .into_iter()
                .map(|entry| match entry {
                    ws_ckpt_common::SnapshotListItem::Full(entry) => entry.id,
                    ws_ckpt_common::SnapshotListItem::Summary(summary) => summary.id,
                })
                .collect::<Vec<_>>();
            let second = exchange(
                &state,
                Request::ListPage {
                    orphans_only: false,
                    workspace: workspace.clone(),
                    limit: 2,
                    cursor: next_cursor,
                },
            )
            .await;
            let Response::ListPageOk { snapshots, .. } = second else {
                panic!("expected second page")
            };
            ids.extend(snapshots.into_iter().map(|entry| match entry {
                ws_ckpt_common::SnapshotListItem::Full(entry) => entry.id,
                ws_ckpt_common::SnapshotListItem::Summary(summary) => summary.id,
            }));
            assert_eq!(ids, ["s-000000", "s-000001", "s-000002", "s-000003"]);

            let response = exchange(
                &state,
                Request::ListPage {
                    orphans_only: false,
                    workspace: workspace.clone(),
                    limit: 2,
                    cursor: Some("not-a-cursor".into()),
                },
            )
            .await;
            assert!(matches!(response, Response::Error { message, .. }
                if message.contains("cursor")));
            let response = exchange(
                &state,
                Request::ListPage {
                    orphans_only: false,
                    workspace,
                    limit: 0,
                    cursor: None,
                },
            )
            .await;
            assert!(
                matches!(response, Response::Error { message, .. } if message.contains("between 1"))
            );
        }

        let first = exchange(
            &state,
            Request::ListPage {
                orphans_only: false,
                workspace: Some("ws-b".into()),
                limit: 1,
                cursor: None,
            },
        )
        .await;
        let Response::ListPageOk {
            next_cursor: Some(ws_b_cursor),
            ..
        } = first
        else {
            panic!("expected ws-b continuation cursor")
        };
        let scope_error = exchange(
            &state,
            Request::ListPage {
                orphans_only: false,
                workspace: Some("ws-a".into()),
                limit: 1,
                cursor: Some(ws_b_cursor.clone()),
            },
        )
        .await;
        assert!(matches!(scope_error, Response::Error { message, .. }
            if message.contains("does not match")));

        {
            let arc = state.get_by_wsid("ws-b").unwrap();
            let mut guard = arc.write().await;
            guard.remove_snapshot("s-000001");
            guard.insert_snapshot(
                "s-000000a".into(),
                SnapshotMeta {
                    message: Some("inserted within first-page bound".into()),
                    metadata: None,
                    pinned: false,
                    created_at,
                    missing: false,
                    parent_id: None,
                    child_ids: vec![],
                },
            );
            guard.insert_snapshot(
                "s-newer".into(),
                SnapshotMeta {
                    message: Some("newer than first-page bound".into()),
                    metadata: None,
                    pinned: false,
                    created_at: created_at + chrono::Duration::seconds(1),
                    missing: false,
                    parent_id: None,
                    child_ids: vec![],
                },
            );
        }
        let second = exchange(
            &state,
            Request::ListPage {
                orphans_only: false,
                workspace: Some("ws-b".into()),
                limit: 10,
                cursor: Some(ws_b_cursor),
            },
        )
        .await;
        let Response::ListPageOk {
            snapshots,
            next_cursor,
        } = second
        else {
            panic!("expected ws-b continuation page")
        };
        assert!(next_cursor.is_none());
        assert!(matches!(snapshots.as_slice(),
            [ws_ckpt_common::SnapshotListItem::Full(entry)] if entry.id == "s-000000a"));

        let response = exchange(
            &state,
            Request::Status {
                workspace: Some("ws-a".into()),
            },
        )
        .await;
        assert!(
            matches!(response, Response::StatusOk { report } if report.workspaces[0].snapshot_count == 100_000)
        );
        let response = exchange(
            &state,
            Request::List {
                workspace: Some("ws-b".into()),
                format: None,
            },
        )
        .await;
        assert!(matches!(response, Response::ListOk { snapshots } if snapshots.len() == 3));
        let response = exchange(
            &state,
            Request::ListPage {
                orphans_only: false,
                workspace: Some("unknown".into()),
                limit: 2,
                cursor: None,
            },
        )
        .await;
        assert!(matches!(
            response,
            Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                ..
            }
        ));

        let arc = state.get_by_wsid("ws-a").unwrap();
        arc.write()
            .await
            .index
            .snapshots
            .get_mut("s-000000")
            .unwrap()
            .message = Some("x".repeat(MAX_FRAME_SIZE as usize));
        let response = exchange(
            &state,
            Request::ListPage {
                orphans_only: false,
                workspace: Some("ws-a".into()),
                limit: 1,
                cursor: None,
            },
        )
        .await;
        let Response::ListPageOk { snapshots, .. } = response else {
            panic!("expected summary page")
        };
        assert_eq!(snapshots.len(), 1);
        let ws_ckpt_common::SnapshotListItem::Summary(summary) = &snapshots[0] else {
            panic!("expected oversized entry summary, got {:?}", snapshots[0])
        };
        assert_eq!(summary.id, "s-000000");
        assert_eq!(
            summary.omitted_fields,
            ["message", "metadata", "parent_id", "child_ids"]
        );
        std::fs::remove_file(temp.path().join("ws-a")).unwrap();
        let response = exchange(
            &state,
            Request::ListPage {
                orphans_only: false,
                workspace: Some("ws-a".into()),
                limit: 1,
                cursor: None,
            },
        )
        .await;
        assert!(matches!(response, Response::Error { message, .. } if message.contains("recover")));
    }
}
