use std::path::Path;
use std::sync::Arc;
use std::time::Duration;

use anyhow::Context;
use tokio::io::{AsyncRead, AsyncReadExt, AsyncWrite, AsyncWriteExt};
use tokio::net::UnixListener;
use tokio::sync::Semaphore;
use tokio::task::JoinSet;
use tokio_util::sync::CancellationToken;
use tracing::{error, info};

use crate::state::DaemonState;
use ws_ckpt_common::{
    decode_payload, encode_frame, ErrorCode, Request, Response, WsCkptError, MAX_FRAME_SIZE,
};

const MAX_CONCURRENT_CONNECTIONS: usize = 64;
const HEADER_READ_TIMEOUT: Duration = Duration::from_secs(10);
const PAYLOAD_READ_TIMEOUT: Duration = Duration::from_secs(30);
const RESPONSE_WRITE_TIMEOUT: Duration = Duration::from_secs(30);
const INITIAL_PAYLOAD_CAPACITY: usize = 64 * 1024;

#[derive(Debug, Clone, Copy)]
struct ListenerConfig {
    max_concurrent_connections: usize,
    header_read_timeout: Duration,
    payload_read_timeout: Duration,
    write_timeout: Duration,
}

impl Default for ListenerConfig {
    fn default() -> Self {
        Self {
            max_concurrent_connections: MAX_CONCURRENT_CONNECTIONS,
            header_read_timeout: HEADER_READ_TIMEOUT,
            payload_read_timeout: PAYLOAD_READ_TIMEOUT,
            write_timeout: RESPONSE_WRITE_TIMEOUT,
        }
    }
}

pub async fn run_listener(
    state: Arc<DaemonState>,
    cancel: CancellationToken,
) -> anyhow::Result<()> {
    run_listener_with_config(state, cancel, ListenerConfig::default()).await
}

async fn run_listener_with_config(
    state: Arc<DaemonState>,
    cancel: CancellationToken,
    config: ListenerConfig,
) -> anyhow::Result<()> {
    let listener = bind_socket(&state.socket_path).await?;

    // Accept loop bounded by a connection semaphore so stalled peers cannot
    // exhaust file descriptors or spawn unbounded tasks.
    let connection_permits = Arc::new(Semaphore::new(config.max_concurrent_connections.max(1)));
    let mut join_set = JoinSet::new();
    let mut retry_delay = Duration::from_millis(50);

    loop {
        let permit = tokio::select! {
            biased;
            _ = cancel.cancelled() => {
                info!("Listener received cancellation signal");
                break;
            }
            permit = Arc::clone(&connection_permits).acquire_owned() => {
                match permit {
                    Ok(permit) => permit,
                    Err(_) => {
                        error!("Connection semaphore closed unexpectedly");
                        break;
                    }
                }
            }
        };

        // Reap finished connections before waiting for the next accept.
        while join_set.try_join_next().is_some() {}

        tokio::select! {
            biased;
            _ = cancel.cancelled() => {
                drop(permit);
                info!("Listener received cancellation signal");
                break;
            }
            result = listener.accept() => {
                match result {
                    Ok((stream, _addr)) => {
                        retry_delay = Duration::from_millis(50);
                        let connection_state = Arc::clone(&state);
                        join_set.spawn(state.pending_writes.track(async move {
                            let _permit = permit;
                            if let Err(e) = handle_connection_with_config(stream, connection_state, config).await {
                                error!("Connection error: {:#}", e);
                            }
                        }));
                    }
                    Err(e) => {
                        drop(permit);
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

fn new_payload_buffer(expected_len: usize) -> Vec<u8> {
    Vec::with_capacity(expected_len.min(INITIAL_PAYLOAD_CAPACITY))
}

async fn read_frame_payload_into<R: AsyncRead + Unpin>(
    reader: &mut R,
    payload: &mut Vec<u8>,
    expected_len: u32,
    timeout: Duration,
) -> anyhow::Result<()> {
    let expected_usize =
        usize::try_from(expected_len).context("Frame length overflows platform usize")?;
    let read_result = tokio::time::timeout(timeout, async {
        let mut limited = (&mut *reader).take(u64::from(expected_len));
        while payload.len() < expected_usize {
            let remaining = expected_usize - payload.len();
            if payload.capacity() == payload.len() {
                let grow_by = remaining.min(payload.capacity().max(INITIAL_PAYLOAD_CAPACITY));
                payload.try_reserve_exact(grow_by).map_err(|err| {
                    std::io::Error::new(
                        std::io::ErrorKind::OutOfMemory,
                        format!("Failed to reserve payload buffer: {err}"),
                    )
                })?;
            }
            let bytes_read = limited.read_buf(payload).await?;
            if bytes_read == 0 {
                break;
            }
        }
        Ok::<(), std::io::Error>(())
    })
    .await;

    match read_result {
        Ok(Ok(())) => {
            if payload.len() != expected_usize {
                anyhow::bail!(
                    "Truncated frame payload: expected {} bytes, got {} bytes",
                    expected_usize,
                    payload.len()
                );
            }
            Ok(())
        }
        Ok(Err(err)) => Err(err).context("Failed to read frame payload"),
        Err(_) => anyhow::bail!(
            "Timed out reading frame payload after {:?} ({}/{} bytes received)",
            timeout,
            payload.len(),
            expected_usize
        ),
    }
}

async fn read_frame_payload<R: AsyncRead + Unpin>(
    reader: &mut R,
    expected_len: u32,
    timeout: Duration,
) -> anyhow::Result<Vec<u8>> {
    let expected_usize =
        usize::try_from(expected_len).context("Frame length overflows platform usize")?;
    let mut payload = new_payload_buffer(expected_usize);
    read_frame_payload_into(reader, &mut payload, expected_len, timeout).await?;
    Ok(payload)
}

async fn write_frame_with_timeout<W: AsyncWrite + Unpin>(
    writer: &mut W,
    frame: &[u8],
    timeout: Duration,
) -> anyhow::Result<()> {
    tokio::time::timeout(timeout, writer.write_all(frame))
        .await
        .map_err(|_| anyhow::anyhow!("Timed out writing response after {:?}", timeout))?
        .context("Failed to write response")
}

#[cfg(test)]
async fn handle_connection(
    stream: tokio::net::UnixStream,
    state: Arc<DaemonState>,
) -> anyhow::Result<()> {
    handle_connection_with_config(stream, state, ListenerConfig::default()).await
}

async fn handle_connection_with_config(
    mut stream: tokio::net::UnixStream,
    state: Arc<DaemonState>,
    config: ListenerConfig,
) -> anyhow::Result<()> {
    // Read 4-byte LE length with deadline
    let len = tokio::time::timeout(config.header_read_timeout, stream.read_u32_le())
        .await
        .map_err(|_| {
            anyhow::anyhow!(
                "Timed out reading frame length after {:?}",
                config.header_read_timeout
            )
        })?
        .context("Failed to read frame length")?;

    // Validate frame size
    if len > MAX_FRAME_SIZE {
        let err_resp = Response::Error {
            code: ErrorCode::InternalError,
            message: format!("Frame too large: {} bytes (max {})", len, MAX_FRAME_SIZE),
        };
        let frame = encode_frame(&err_resp)?;
        write_frame_with_timeout(&mut stream, &frame, config.write_timeout).await?;
        anyhow::bail!("Frame too large: {} bytes", len);
    }

    // Read payload incrementally with bounded initial allocation and deadline
    let payload = read_frame_payload(&mut stream, len, config.payload_read_timeout).await?;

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
            write_frame_with_timeout(&mut stream, &frame, config.write_timeout).await?;
            anyhow::bail!("Failed to read Unix peer credentials: {err}");
        }
    };
    let agent_name = peer_cred
        .pid()
        .map(|p| crate::ops_log::detect_agent_name(p as u32))
        .unwrap_or_else(|| "user".to_string());
    let ops_name = crate::ops_log::ops_name_from_request(&request);

    // Dispatch (intentionally unbounded by I/O timeouts because Btrfs operations can take longer)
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

    // Write encoded response with deadline
    write_frame_with_timeout(&mut stream, &frame, config.write_timeout).await?;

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

    fn short_tempdir() -> tempfile::TempDir {
        tempfile::Builder::new()
            .prefix("wck-")
            .tempdir_in("/tmp")
            .unwrap()
    }

    fn test_state(temp: &tempfile::TempDir) -> Arc<DaemonState> {
        let backend = Arc::new(crate::backends::btrfs_loop::BtrfsLoopBackend::new(
            temp.path().join("data"),
            temp.path().join("test.img"),
        ));
        let config = DaemonConfig {
            socket_path: temp.path().join("daemon.sock"),
            ..DaemonConfig::default()
        };
        Arc::new(DaemonState::new(config, backend, temp.path().join("state")))
    }

    async fn connect_when_ready(socket_path: &std::path::Path) -> tokio::net::UnixStream {
        tokio::time::timeout(Duration::from_secs(2), async {
            loop {
                match tokio::net::UnixStream::connect(socket_path).await {
                    Ok(stream) => return stream,
                    Err(_) => tokio::time::sleep(Duration::from_millis(5)).await,
                }
            }
        })
        .await
        .expect("listener socket did not become ready in time")
    }

    async fn round_trip_on_stream(
        stream: &mut tokio::net::UnixStream,
        request: &Request,
    ) -> Response {
        stream
            .write_all(&encode_frame(request).unwrap())
            .await
            .unwrap();
        let len = stream.read_u32_le().await.unwrap();
        assert!(len <= MAX_FRAME_SIZE);
        let mut payload = vec![0u8; len as usize];
        stream.read_exact(&mut payload).await.unwrap();
        decode_payload(&payload).unwrap()
    }

    async fn round_trip_socket(socket_path: &std::path::Path, request: &Request) -> Response {
        let mut stream = connect_when_ready(socket_path).await;
        round_trip_on_stream(&mut stream, request).await
    }

    #[tokio::test]
    async fn read_frame_payload_stalled_max_frame_times_out_without_preallocating() {
        let (mut server, _client) = tokio::io::duplex(64);
        let mut buf = new_payload_buffer(MAX_FRAME_SIZE as usize);
        assert_eq!(buf.capacity(), INITIAL_PAYLOAD_CAPACITY);

        let err = read_frame_payload_into(
            &mut server,
            &mut buf,
            MAX_FRAME_SIZE,
            Duration::from_millis(40),
        )
        .await
        .unwrap_err();
        assert!(
            err.to_string().contains("Timed out reading frame payload"),
            "unexpected error: {err:#}"
        );
        assert!(
            buf.capacity() <= INITIAL_PAYLOAD_CAPACITY,
            "stalled 16 MiB header grew buffer capacity to {}",
            buf.capacity()
        );
    }

    #[tokio::test]
    async fn read_frame_payload_truncated_eof_fails_cleanly_without_preallocating() {
        let (mut server, mut client) = tokio::io::duplex(64);
        client.write_all(&[0x5Au8; 32]).await.unwrap();
        drop(client);

        let mut buf = new_payload_buffer(MAX_FRAME_SIZE as usize);
        let err = read_frame_payload_into(
            &mut server,
            &mut buf,
            MAX_FRAME_SIZE,
            Duration::from_secs(5),
        )
        .await
        .unwrap_err();
        assert!(
            err.to_string().contains("Truncated frame payload"),
            "unexpected error: {err:#}"
        );
        assert_eq!(buf.len(), 32);
        assert!(
            buf.capacity() <= INITIAL_PAYLOAD_CAPACITY,
            "truncated 16 MiB header grew buffer capacity to {}",
            buf.capacity()
        );
    }

    #[tokio::test]
    async fn read_frame_payload_grows_incrementally_to_exact_length() {
        const PAYLOAD_LEN: usize = 200_000;
        let expected: Vec<u8> = (0..PAYLOAD_LEN).map(|i| (i % 251) as u8).collect();
        let (mut server, mut client) = tokio::io::duplex(8 * 1024);

        let to_send = expected.clone();
        let writer = tokio::spawn(async move {
            client.write_all(&to_send).await.unwrap();
            // Keep write half open to verify `.take()` stops at exact frame boundary.
            client
        });

        let payload = read_frame_payload(&mut server, PAYLOAD_LEN as u32, Duration::from_secs(5))
            .await
            .unwrap();
        assert_eq!(payload, expected);
        assert_eq!(payload.capacity(), PAYLOAD_LEN);
        drop(writer.await.unwrap());
    }

    #[tokio::test]
    async fn write_frame_times_out_when_peer_stops_reading() {
        let (_reader, mut writer) = tokio::io::duplex(16);
        let err = write_frame_with_timeout(&mut writer, &[0xAB; 1024], Duration::from_millis(40))
            .await
            .unwrap_err();
        assert!(
            err.to_string().contains("Timed out writing response"),
            "unexpected error: {err:#}"
        );
    }

    #[tokio::test]
    async fn handle_connection_rejects_stalled_truncated_and_oversized_frames() {
        let temp = short_tempdir();
        let state = test_state(&temp);
        let fast_config = ListenerConfig {
            max_concurrent_connections: 2,
            header_read_timeout: Duration::from_millis(40),
            payload_read_timeout: Duration::from_millis(40),
            write_timeout: Duration::from_millis(40),
        };

        // 1. Stalled before sending 4-byte length header
        let (_client_idle, server_idle) = tokio::net::UnixStream::pair().unwrap();
        let err = handle_connection_with_config(server_idle, state.clone(), fast_config)
            .await
            .unwrap_err();
        assert!(
            err.to_string().contains("Timed out reading frame length"),
            "unexpected error: {err:#}"
        );

        // 2. Truncated payload claiming MAX_FRAME_SIZE fails immediately on EOF
        let (mut client_trunc, server_trunc) = tokio::net::UnixStream::pair().unwrap();
        client_trunc
            .write_all(&MAX_FRAME_SIZE.to_le_bytes())
            .await
            .unwrap();
        client_trunc.write_all(&[0u8; 16]).await.unwrap();
        client_trunc.shutdown().await.unwrap();
        let err = handle_connection_with_config(
            server_trunc,
            state.clone(),
            ListenerConfig {
                payload_read_timeout: Duration::from_secs(5),
                ..fast_config
            },
        )
        .await
        .unwrap_err();
        assert!(
            err.to_string().contains("Truncated frame payload"),
            "unexpected error: {err:#}"
        );

        // 3. Oversized frame (> MAX_FRAME_SIZE) returns Error response and bails cleanly
        let (mut client_big, server_big) = tokio::net::UnixStream::pair().unwrap();
        let oversized_len = MAX_FRAME_SIZE + 1;
        let client_task = async {
            client_big
                .write_all(&oversized_len.to_le_bytes())
                .await
                .unwrap();
            let resp_len = client_big.read_u32_le().await.unwrap();
            let mut resp_payload = vec![0u8; resp_len as usize];
            client_big.read_exact(&mut resp_payload).await.unwrap();
            decode_payload::<Response>(&resp_payload).unwrap()
        };
        let (server_res, resp) = tokio::join!(
            handle_connection_with_config(server_big, state, fast_config),
            client_task
        );
        let err = server_res.unwrap_err();
        assert!(
            err.to_string().contains("Frame too large"),
            "unexpected error: {err:#}"
        );
        assert!(matches!(
            resp,
            Response::Error {
                code: ErrorCode::InternalError,
                message,
            } if message.contains("Frame too large")
        ));
    }

    #[tokio::test]
    async fn listener_stalled_max_frame_clients_timeout_and_valid_requests_succeed() {
        let temp = short_tempdir();
        let state = test_state(&temp);
        let socket_path = state.socket_path.clone();
        let cancel = CancellationToken::new();
        let config = ListenerConfig {
            max_concurrent_connections: 2,
            header_read_timeout: Duration::from_millis(50),
            payload_read_timeout: Duration::from_millis(50),
            write_timeout: Duration::from_millis(50),
        };

        let listener_task = tokio::spawn(run_listener_with_config(
            state.clone(),
            cancel.clone(),
            config,
        ));

        // Ensure listener is bound and accepting before launching stalled peers.
        let initial = round_trip_socket(&socket_path, &Request::Config).await;
        assert!(matches!(initial, Response::ConfigOk { .. }));

        // Launch 4 stalled peers (> concurrency cap of 2): two send nothing, two send
        // 4-byte MAX_FRAME_SIZE headers without payload bytes.
        let mut stalled_clients = Vec::new();
        for idx in 0..4 {
            let mut client = connect_when_ready(&socket_path).await;
            if idx % 2 == 1 {
                client
                    .write_all(&MAX_FRAME_SIZE.to_le_bytes())
                    .await
                    .unwrap();
            }
            stalled_clients.push(client);
        }

        // All 4 stalled connections must be timed out and closed by the daemon.
        for mut client in stalled_clients {
            let eof = tokio::time::timeout(Duration::from_secs(2), client.read_u8())
                .await
                .expect("stalled client was not closed before deadline")
                .unwrap_err();
            assert_eq!(eof.kind(), std::io::ErrorKind::UnexpectedEof);
        }

        // Subsequent normal requests must succeed cleanly.
        let config_resp = tokio::time::timeout(
            Duration::from_secs(2),
            round_trip_socket(&socket_path, &Request::Config),
        )
        .await
        .expect("Config request timed out after stalled clients");
        assert!(matches!(config_resp, Response::ConfigOk { .. }));

        let status_resp = tokio::time::timeout(
            Duration::from_secs(2),
            round_trip_socket(&socket_path, &Request::Status { workspace: None }),
        )
        .await
        .expect("Status request timed out after stalled clients");
        assert!(matches!(status_resp, Response::StatusOk { .. }));

        cancel.cancel();
        listener_task.await.unwrap().unwrap();
    }

    #[tokio::test]
    async fn listener_semaphore_caps_concurrent_connections() {
        let temp = short_tempdir();
        let state = test_state(&temp);
        let socket_path = state.socket_path.clone();
        let cancel = CancellationToken::new();
        let config = ListenerConfig {
            max_concurrent_connections: 2,
            header_read_timeout: Duration::from_secs(5),
            payload_read_timeout: Duration::from_secs(5),
            write_timeout: Duration::from_secs(5),
        };

        let listener_task = tokio::spawn(run_listener_with_config(
            state.clone(),
            cancel.clone(),
            config,
        ));

        let initial = round_trip_socket(&socket_path, &Request::Config).await;
        assert!(matches!(initial, Response::ConfigOk { .. }));

        // Hold both concurrency permits with two stalled payload clients.
        let mut c1 = connect_when_ready(&socket_path).await;
        c1.write_all(&1024u32.to_le_bytes()).await.unwrap();
        let mut c2 = connect_when_ready(&socket_path).await;
        c2.write_all(&1024u32.to_le_bytes()).await.unwrap();

        // A third client connects and writes a valid Status request, but cannot be
        // served until one of the two active permits is released.
        let mut c3 = connect_when_ready(&socket_path).await;
        c3.write_all(&encode_frame(&Request::Status { workspace: None }).unwrap())
            .await
            .unwrap();
        assert!(
            tokio::time::timeout(Duration::from_millis(60), c3.readable())
                .await
                .is_err(),
            "third connection should wait while all connection permits are held"
        );

        // Closing c1 frees a permit immediately; c3 should now receive StatusOk.
        drop(c1);
        let response = tokio::time::timeout(Duration::from_secs(2), async {
            let len = c3.read_u32_le().await.unwrap();
            let mut payload = vec![0u8; len as usize];
            c3.read_exact(&mut payload).await.unwrap();
            decode_payload::<Response>(&payload).unwrap()
        })
        .await
        .expect("queued client did not complete after permit was released");
        assert!(matches!(response, Response::StatusOk { .. }));

        drop(c2);
        cancel.cancel();
        listener_task.await.unwrap().unwrap();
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

        let own_subvol = state.backend.data_root().join("ws-own");
        let foreign_subvol = state.backend.data_root().join("ws-foreign");
        std::fs::create_dir_all(&own_subvol).unwrap();
        std::fs::create_dir_all(&foreign_subvol).unwrap();
        let own_ws = temp.path().join("ws-own");
        let foreign_ws = temp.path().join("ws-foreign");
        std::os::unix::fs::symlink(&own_subvol, &own_ws).unwrap();
        std::os::unix::fs::symlink(&foreign_subvol, &foreign_ws).unwrap();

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

        // 2. Static namespace metadata reads remain readable across UIDs over real peer_cred().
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
        assert!(
            snapshots.iter().any(|s| s.id == "snap-foreign"),
            "namespace list should remain readable across UIDs: {snapshots:?}"
        );

        let orphans_resp = exchange(&state, Request::ListOrphans { workspace: None }).await;
        assert!(matches!(orphans_resp, Response::ListOk { .. }));

        let foreign_status = exchange(
            &state,
            Request::Status {
                workspace: Some("ws-foreign".into()),
            },
        )
        .await;
        assert!(
            matches!(foreign_status, Response::StatusOk { .. }),
            "expected StatusOk for foreign namespace status read, got {foreign_status:?}"
        );

        if caller_uid != 0 {
            // 3. Non-root ReloadGlobalConfig still returns PermissionDenied.
            let reload_resp = exchange(&state, Request::ReloadGlobalConfig).await;
            assert!(matches!(
                reload_resp,
                Response::Error {
                    code: ErrorCode::PermissionDenied,
                    ..
                }
            ));
        }
    }
}
