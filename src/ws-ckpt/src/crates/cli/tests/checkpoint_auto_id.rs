//! End-to-end CLI tests for auto-generated checkpoint ID uniqueness and
//! collision retry under concurrent invocations.

use std::collections::HashSet;
use std::io::{Read, Write};
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::PathBuf;
use std::process::Command;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::{Arc, Barrier, Mutex};
use std::thread::{self, JoinHandle};
use std::time::Duration;

use ws_ckpt_common::{decode_payload, encode_frame, ErrorCode, Request, Response, MAX_FRAME_SIZE};

static NEXT_SOCKET: AtomicUsize = AtomicUsize::new(0);

struct SocketDir(PathBuf);

impl SocketDir {
    fn new() -> Self {
        let path = std::env::temp_dir().join(format!(
            "ckpt-auto-id-{}-{}",
            std::process::id(),
            NEXT_SOCKET.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir(&path).expect("create isolated socket directory");
        Self(
            path.canonicalize()
                .expect("resolve isolated socket directory"),
        )
    }
}

impl Drop for SocketDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

#[derive(Debug, Clone)]
struct RecordedCheckpoint {
    workspace: String,
    id: String,
    message: Option<String>,
    metadata: Option<String>,
}

struct MockState {
    seen_ids: HashSet<String>,
    requests: Vec<RecordedCheckpoint>,
    remaining_collisions: usize,
    drop_reply: bool,
}

struct MockCheckpointDaemon {
    socket: PathBuf,
    stop: Arc<AtomicBool>,
    server: Option<JoinHandle<()>>,
    state: Arc<Mutex<MockState>>,
}

impl MockCheckpointDaemon {
    fn start(socket: PathBuf, forced_collisions: usize) -> Self {
        let listener = UnixListener::bind(&socket).expect("bind mock daemon socket");
        listener
            .set_nonblocking(true)
            .expect("configure nonblocking listener");
        let stop = Arc::new(AtomicBool::new(false));
        let state = Arc::new(Mutex::new(MockState {
            seen_ids: HashSet::new(),
            requests: Vec::new(),
            remaining_collisions: forced_collisions,
            drop_reply: false,
        }));

        let stop_flag = Arc::clone(&stop);
        let state_for_server = Arc::clone(&state);
        let server = thread::spawn(move || {
            let mut workers = Vec::new();
            loop {
                match listener.accept() {
                    Ok((stream, _)) => {
                        let state = Arc::clone(&state_for_server);
                        workers.push(thread::spawn(move || {
                            handle_peer(stream, state);
                        }));
                    }
                    Err(err) if err.kind() == std::io::ErrorKind::WouldBlock => {
                        if stop_flag.load(Ordering::Acquire) {
                            break;
                        }
                        thread::sleep(Duration::from_millis(1));
                    }
                    Err(err) => panic!("mock daemon accept failed: {err}"),
                }
            }
            for worker in workers {
                let _ = worker.join();
            }
        });

        Self {
            socket,
            stop,
            server: Some(server),
            state,
        }
    }

    fn shutdown(mut self) -> (HashSet<String>, Vec<RecordedCheckpoint>) {
        self.stop.store(true, Ordering::Release);
        if let Some(handle) = self.server.take() {
            handle.join().expect("mock daemon thread completed");
        }
        let _ = std::fs::remove_file(&self.socket);
        let state = self.state.lock().unwrap();
        (state.seen_ids.clone(), state.requests.clone())
    }
}

impl Drop for MockCheckpointDaemon {
    fn drop(&mut self) {
        self.stop.store(true, Ordering::Release);
        if let Some(handle) = self.server.take() {
            let _ = handle.join();
        }
        let _ = std::fs::remove_file(&self.socket);
    }
}

fn handle_peer(mut stream: UnixStream, state: Arc<Mutex<MockState>>) {
    let _ = stream.set_nonblocking(false);
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let _ = stream.set_write_timeout(Some(Duration::from_secs(5)));

    let mut len_buf = [0u8; 4];
    if stream.read_exact(&mut len_buf).is_err() {
        return;
    }
    let len = u32::from_le_bytes(len_buf);
    assert!(len <= MAX_FRAME_SIZE, "frame length {len} exceeds limit");
    let mut payload = vec![0u8; len as usize];
    if stream.read_exact(&mut payload).is_err() {
        return;
    }
    let request: Request = decode_payload(&payload).expect("decode CLI request");
    let response = match request {
        Request::Checkpoint {
            workspace,
            id,
            message,
            metadata,
            ..
        } => {
            let mut guard = state.lock().unwrap();
            guard.requests.push(RecordedCheckpoint {
                workspace,
                id: id.clone(),
                message,
                metadata,
            });
            let force_collision = if guard.remaining_collisions > 0 {
                guard.remaining_collisions -= 1;
                true
            } else {
                false
            };
            if force_collision || !guard.seen_ids.insert(id.clone()) {
                Response::Error {
                    code: ErrorCode::SnapshotAlreadyExists,
                    message: format!("snapshot id '{}' already exists in workspace", id),
                }
            } else if guard.drop_reply {
                // The snapshot exists but the client never receives its receipt.
                return;
            } else {
                Response::CheckpointOk { snapshot_id: id }
            }
        }
        Request::HealthAdvisory => Response::HealthAdvisoryOk {
            over_limit_workspace_count: 0,
            fs_total_bytes: 0,
            fs_used_bytes: 0,
        },
        other => panic!("unexpected CLI request: {other:?}"),
    };
    let frame = encode_frame(&response).expect("encode mock response");
    let _ = stream.write_all(&frame);
}

#[test]
fn concurrent_auto_id_checkpoints_never_collide() {
    const BURSTS: usize = 3;
    const WORKERS_PER_BURST: usize = 16;

    let socket_dir = SocketDir::new();
    let socket = socket_dir.0.join("ckpt.sock");
    let daemon = MockCheckpointDaemon::start(socket.clone(), 0);

    for burst in 0..BURSTS {
        let barrier = Arc::new(Barrier::new(WORKERS_PER_BURST));
        let mut handles = Vec::with_capacity(WORKERS_PER_BURST);
        for worker in 0..WORKERS_PER_BURST {
            let barrier = Arc::clone(&barrier);
            let socket = socket.clone();
            handles.push(thread::spawn(move || {
                barrier.wait();
                let output = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
                    .env("WS_CKPT_SOCKET", &socket)
                    .args(["checkpoint", "-w", "/tmp/ws-demo"])
                    .output()
                    .expect("run ws-ckpt checkpoint");
                assert!(
                    output.status.success(),
                    "burst {burst} worker {worker} failed: stdout={:?} stderr={:?}",
                    String::from_utf8_lossy(&output.stdout),
                    String::from_utf8_lossy(&output.stderr)
                );
                let stdout = String::from_utf8_lossy(&output.stdout);
                assert!(
                    stdout.contains("Checkpoint created: ckpt-"),
                    "unexpected stdout: {stdout:?}"
                );
            }));
        }
        for handle in handles {
            handle.join().expect("worker completed");
        }
    }

    let (seen_ids, _) = daemon.shutdown();
    assert_eq!(seen_ids.len(), BURSTS * WORKERS_PER_BURST);
    for id in &seen_ids {
        assert_eq!(
            ws_ckpt_common::validate_snapshot_id(id),
            Ok(()),
            "generated id {id:?} failed validation"
        );
    }
}

#[test]
fn auto_id_checkpoint_retries_when_daemon_reports_collision() {
    let socket_dir = SocketDir::new();
    let socket = socket_dir.0.join("ckpt.sock");
    let daemon = MockCheckpointDaemon::start(socket.clone(), 2);

    let output = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
        .env("WS_CKPT_SOCKET", &socket)
        .args([
            "checkpoint",
            "-w",
            "/tmp/ws-demo",
            "-m",
            "retry message",
            "--metadata",
            r#"{"burst":1}"#,
        ])
        .output()
        .expect("run ws-ckpt checkpoint");

    assert!(
        output.status.success(),
        "expected retry to succeed: stdout={:?} stderr={:?}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );

    let (seen_ids, requests) = daemon.shutdown();
    assert_eq!(requests.len(), 3, "expected 2 collisions then 1 success");
    let attempted_ids: HashSet<&str> = requests.iter().map(|r| r.id.as_str()).collect();
    assert_eq!(attempted_ids.len(), 3, "each retry must pick a fresh ID");
    for req in &requests {
        assert_eq!(req.workspace, "/tmp/ws-demo");
        assert_eq!(req.message.as_deref(), Some("retry message"));
        assert_eq!(req.metadata.as_deref(), Some(r#"{"burst":1}"#));
    }
    let created_id = &requests[2].id;
    assert!(seen_ids.contains(created_id));
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(
        stdout.contains(&format!("Checkpoint created: {created_id}")),
        "stdout {stdout:?} missing created ID {created_id:?}"
    );
}

#[test]
fn explicit_snapshot_id_still_fails_with_snapshot_already_exists() {
    let socket_dir = SocketDir::new();
    let socket = socket_dir.0.join("ckpt.sock");
    let daemon = MockCheckpointDaemon::start(socket.clone(), 0);

    let first = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
        .env("WS_CKPT_SOCKET", &socket)
        .args(["checkpoint", "-w", "/tmp/ws-demo", "-s", "fixed-snap"])
        .output()
        .expect("run first explicit checkpoint");
    assert!(
        first.status.success(),
        "first explicit checkpoint should succeed: {first:?}"
    );

    for flag in ["-s", "-i"] {
        let duplicate = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
            .env("WS_CKPT_SOCKET", &socket)
            .args(["checkpoint", "-w", "/tmp/ws-demo", flag, "fixed-snap"])
            .output()
            .expect("run duplicate explicit checkpoint");
        assert_eq!(
            duplicate.status.code(),
            Some(1),
            "duplicate explicit checkpoint ({flag}) must fail: {duplicate:?}"
        );
        let stderr = String::from_utf8_lossy(&duplicate.stderr);
        assert!(
            stderr.contains("already exists"),
            "stderr missing collision message: {stderr:?}"
        );
        assert!(
            stderr.contains("Please use a different snapshot ID."),
            "stderr missing user guidance: {stderr:?}"
        );
    }

    let (seen_ids, requests) = daemon.shutdown();
    assert_eq!(seen_ids.len(), 1);
    assert!(seen_ids.contains("fixed-snap"));
    assert_eq!(
        requests.len(),
        3,
        "explicit duplicate IDs must not trigger collision retries"
    );
}

#[test]
fn checkpoint_json_reports_the_final_auto_id_and_never_retries_a_lost_reply() {
    let dir = SocketDir::new();
    let socket = dir.0.join("ckpt.sock");
    let daemon = MockCheckpointDaemon::start(socket.clone(), 2);
    let run = |exit| {
        let output = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
            .env("WS_CKPT_SOCKET", &socket)
            .args([
                "checkpoint",
                "--json",
                "-w",
                // A generated-format ID passes through unchanged; a bare
                // `ws-demo` would resolve as a relative directory path.
                "ws-abc123",
                "-m",
                "note",
                "--metadata",
                r#"{"k":1}"#,
            ])
            .output()
            .unwrap();
        assert_eq!(output.status.code(), Some(exit), "{output:?}");
        serde_json::from_slice::<serde_json::Value>(&output.stdout).unwrap()
    };
    let created = run(0);
    daemon.state.lock().unwrap().drop_reply = true;
    let lost = run(1);
    let (ids, attempts) = daemon.shutdown();
    assert_eq!(attempts.len(), 4);
    assert_eq!(created["snapshot_id"], attempts[2].id);
    assert!(ids.contains(&attempts[2].id));
    assert!(ids.contains(&attempts[3].id));
    for req in attempts {
        assert_eq!(req.workspace, "ws-abc123");
        assert_eq!(req.message.as_deref(), Some("note"));
        assert_eq!(req.metadata.as_deref(), Some(r#"{"k":1}"#));
    }
    assert_eq!(lost["status"], "unknown");
    assert_eq!(lost["code"], "IpcError");
    assert!(lost.get("created").unwrap().is_null());
}
