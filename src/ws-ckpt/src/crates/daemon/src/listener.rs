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
    let drain = async { while join_set.join_next().await.is_some() {} };
    if tokio::time::timeout(Duration::from_secs(10), drain)
        .await
        .is_err()
    {
        error!("Timed out waiting for in-flight connections; aborting remaining tasks");
        join_set.abort_all();
    }

    let _ = std::fs::remove_file(&state.socket_path);
    info!("Listener shut down");
    Ok(())
}

async fn wait_before_retry(delay: Duration, cancel: &CancellationToken) -> bool {
    tokio::select! {
        _ = tokio::time::sleep(delay) => true,
        _ = cancel.cancelled() => false,
    }
}

async fn bind_socket(socket_path: &Path) -> anyhow::Result<UnixListener> {
    // 1. Clean up residual socket file
    let _ = std::fs::remove_file(socket_path);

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
        let _ = std::fs::remove_file(socket_path);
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

    let peer_cred = match stream.peer_cred() {
        Ok(cred) => cred,
        Err(err) => {
            let err_resp = Response::Error {
                code: ErrorCode::IoError,
                message: format!(
                    "permission denied: failed to verify Unix peer credentials: {err}"
                ),
            };
            let frame = encode_frame(&err_resp)?;
            stream.write_all(&frame).await?;
            anyhow::bail!("Failed to read Unix peer credentials: {err}");
        }
    };
    let agent_name = peer_cred
        .pid()
        .map(|p| crate::ops_log::detect_agent_name(p as u32))
        .unwrap_or_else(|| "user".to_string());
    let ops_name = crate::ops_log::ops_name_from_request(&request);

    // Dispatch
    let context = crate::dispatcher::DispatchContext::new(Some(peer_cred.uid()));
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

    #[tokio::test]
    async fn unix_socket_peer_cred_scopes_unscoped_reads_and_global_config() {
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
        let caller_uid = nix::unistd::geteuid().as_raw();
        let foreign_uid = caller_uid.saturating_add(1000).max(1);

        let own_ws = temp.path().join("ws-own");
        let foreign_ws = temp.path().join("ws-foreign");
        std::fs::create_dir(&own_ws).unwrap();
        std::fs::create_dir(&foreign_ws).unwrap();

        let created_at = chrono::Utc::now();
        let meta = SnapshotMeta {
            message: None,
            metadata: None,
            pinned: false,
            created_at,
            missing: false,
            parent_id: None,
            child_ids: vec![],
        };

        let mut own_index = SnapshotIndex::new(own_ws.clone());
        own_index.owner_uid = Some(caller_uid);
        own_index.snapshots.insert("snap-own".into(), meta.clone());
        state
            .register_workspace("ws-own".into(), own_ws, own_index)
            .unwrap();

        let mut foreign_index = SnapshotIndex::new(foreign_ws.clone());
        foreign_index.owner_uid = Some(foreign_uid);
        foreign_index
            .snapshots
            .insert("snap-foreign".into(), meta.clone());
        state
            .register_workspace("ws-foreign".into(), foreign_ws, foreign_index)
            .unwrap();

        // 1. Read-only global config queries remain accessible over real Unix socket.
        assert!(matches!(
            exchange(&state, Request::Config).await,
            Response::ConfigOk { .. }
        ));
        assert!(matches!(
            exchange(&state, Request::ConfigOverview).await,
            Response::ConfigOverviewOk { .. }
        ));

        // 2. Unscoped List and ListOrphans use real peer_cred() to scope non-root callers.
        let list_resp = exchange(
            &state,
            Request::List {
                workspace: None,
                format: None,
            },
        )
        .await;
        let Response::ListOk { snapshots } = list_resp else {
            panic!("expected ListOk, got {list_resp:?}");
        };
        assert!(snapshots.iter().any(|s| s.id == "snap-own"));
        if caller_uid != 0 {
            assert!(
                !snapshots.iter().any(|s| s.id == "snap-foreign"),
                "non-root peer_cred must exclude foreign snapshots: {snapshots:?}"
            );
        }

        let orphans_resp = exchange(&state, Request::ListOrphans { workspace: None }).await;
        assert!(matches!(orphans_resp, Response::ListOk { .. }));

        if caller_uid != 0 {
            // 3. Non-root ReloadGlobalConfig and foreign-workspace access return PermissionDenied.
            let reload_resp = exchange(&state, Request::ReloadGlobalConfig).await;
            assert!(matches!(
                reload_resp,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    ..
                }
            ));
            let foreign_status = exchange(
                &state,
                Request::Status {
                    workspace: Some("ws-foreign".into()),
                },
            )
            .await;
            assert!(matches!(
                foreign_status,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    ..
                }
            ));
        }
    }
}
