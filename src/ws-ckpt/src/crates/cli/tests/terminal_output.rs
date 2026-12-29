use std::io::{Read, Write};
use std::os::unix::fs::MetadataExt;
use std::os::unix::net::UnixListener;
use std::path::PathBuf;
use std::process::{Command, Output};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::Duration;

use serde_json::{json, Value};
use ws_ckpt_common::{
    decode_payload, encode_frame, escape_terminal_text, CleanupPreview, CleanupRetention,
    ConfigReport, EffectivePolicy, ErrorCode, GlobalPolicySnapshot, GuardedRollbackEvidenceV2,
    GuardedRollbackOutcomeV2, GuardedRollbackRejectionCodeV2, RecoveryPreview, Request, Response,
    SnapshotRef, StatusReport, WorkspaceGenerationTokenV2, WorkspaceInfo, WorkspacePolicy,
    WorkspaceTreeNode, GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2,
};

struct SocketDir(PathBuf);

impl SocketDir {
    fn new() -> Self {
        static NEXT_ID: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "ws-ckpt-output-{}-{}",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir(&path).unwrap();
        Self(path)
    }
}

impl Drop for SocketDir {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn run_cli(socket_dir: &SocketDir, args: &[&str], responses: Vec<Response>) -> Output {
    let output = run_cli_with_input(socket_dir, args, responses, None);
    assert!(output.status.success(), "{output:?}");
    output
}

fn reload_config_ok() -> Response {
    Response::ReloadConfigOk {
        config: ConfigReport {
            mount_path: "/tmp/mount".into(),
            socket_path: "/tmp/ckpt.sock".into(),
            log_level: "info".into(),
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(20),
            auto_cleanup_interval_secs: 86_400,
            health_check_interval_secs: 300,
            img_size: 30,
            img_max_percent: 40.0,
        },
        file: None,
    }
}

fn workspace_policy_ok() -> Response {
    Response::WorkspacePolicyOk {
        ws_id: "ws-demo".into(),
        effective: EffectivePolicy {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(7),
        },
        local: WorkspacePolicy {
            auto_cleanup: Some(true),
            auto_cleanup_keep: Some(CleanupRetention::Count(7)),
        },
        global: GlobalPolicySnapshot {
            auto_cleanup: true,
            auto_cleanup_keep: CleanupRetention::Count(20),
        },
    }
}

fn run_cli_with_input(
    socket_dir: &SocketDir,
    args: &[&str],
    responses: Vec<Response>,
    input: Option<&Value>,
) -> Output {
    let encoded = input.map(|value| serde_json::to_vec(value).unwrap());
    run_cli_with_stdin(socket_dir, args, responses, encoded.as_deref())
}

/// Drive the CLI against a mock daemon that answers each request with the
/// next entry of `responses`, feeding `stdin_bytes` to the child's stdin.
fn run_cli_with_stdin(
    socket_dir: &SocketDir,
    args: &[&str],
    responses: Vec<Response>,
    stdin_bytes: Option<&[u8]>,
) -> Output {
    run_cli_with_pipes(socket_dir, args, responses, stdin_bytes, false)
}

fn run_cli_with_pipes(
    socket_dir: &SocketDir,
    args: &[&str],
    responses: Vec<Response>,
    stdin_bytes: Option<&[u8]>,
    close_stdout: bool,
) -> Output {
    let socket = socket_dir.0.join("ckpt.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    listener.set_nonblocking(true).unwrap();
    let mut child = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
        .env("WS_CKPT_SOCKET", &socket)
        .args(args)
        .stdin(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .unwrap();
    if close_stdout {
        // Close the only reader before the mock daemon can send any response.
        drop(child.stdout.take());
    }
    let mut stdin = child.stdin.take().unwrap();
    if let Some(bytes) = stdin_bytes {
        stdin.write_all(bytes).unwrap();
    }
    drop(stdin);

    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    for response in responses {
        let mut stream = loop {
            match listener.accept() {
                Ok((stream, _)) => break stream,
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    if child.try_wait().unwrap().is_some() || std::time::Instant::now() >= deadline
                    {
                        let _ = child.kill();
                        let output = child.wait_with_output().unwrap();
                        panic!("CLI stopped before sending its request: {output:?}");
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(e) => panic!("IPC accept failed: {e}"),
            }
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut len = [0; 4];
        stream.read_exact(&mut len).unwrap();
        let mut payload = vec![0; u32::from_le_bytes(len) as usize];
        stream.read_exact(&mut payload).unwrap();
        let request: Request = decode_payload(&payload).unwrap();
        match &response {
            Response::StatusOk { .. } => assert!(matches!(request, Request::Status { .. })),
            Response::WorkspaceListOk { .. } => assert!(matches!(request, Request::WorkspaceList)),
            Response::RollbackOk { to, .. } => {
                assert!(matches!(request, Request::Rollback { to: Some(id), .. } if id == *to));
            }
            Response::DeleteOk { target } => {
                assert!(matches!(request, Request::Delete { snapshot, .. } if snapshot == *target));
            }
            Response::WorkspaceIdentityV2Ok {
                registered_path, ..
            } => {
                assert!(
                    matches!(request, Request::WorkspaceIdentityV2 { registration_path }
                    if registration_path == *registered_path)
                );
            }
            Response::GuardedRollbackV2Rejected { .. } => {
                assert!(matches!(request, Request::GuardedRollbackV2 {
                    target_snapshot_id, operation_id, ..
                } if target_snapshot_id == "s1" && operation_id == "op-123"));
            }
            Response::GuardedRollbackEvidenceV2Ok { .. } => {
                assert!(matches!(request, Request::GuardedRollbackEvidenceV2 {
                    ws_id, operation_id, ..
                } if ws_id == "ws-abc123" && operation_id == "op-123"));
            }
            _ => {}
        }
        stream.write_all(&encode_frame(&response).unwrap()).unwrap();
    }
    drop(listener);
    std::fs::remove_file(socket).unwrap();
    child.wait_with_output().unwrap()
}

#[test]
fn reload_failure_is_nonzero_and_escapes_diagnostics() {
    let dir = SocketDir::new();
    let output = run_cli_with_stdin(
        &dir,
        &["reload"],
        vec![Response::Error {
            code: ErrorCode::InternalError,
            message: "ws-demo: bad\npolicy\tvalue\u{1b}[2J".into(),
        }],
        None,
    );

    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert!(stderr.contains("Daemon reload failed"), "{stderr}");
    assert!(
        stderr.contains("bad\\npolicy\\tvalue\\u{1b}[2J"),
        "{stderr}"
    );
    assert!(!stderr.contains("bad\npolicy"), "{stderr}");
    assert!(!stderr.contains("\u{1b}[2J"), "{stderr}");
}

#[test]
fn workspace_config_warns_before_showing_retained_json_policy() {
    let dir = SocketDir::new();
    let mut responses = Vec::new();
    if std::fs::metadata("/proc/self").is_ok_and(|metadata| metadata.uid() == 0) {
        responses.push(reload_config_ok());
    }
    responses.push(Response::Error {
        code: ErrorCode::InternalError,
        message: "Failed to reload policy for workspace ws-demo: bad\npolicy\u{1b}[2J; preserving live in-memory policy. The config view may not match policy.toml.".into(),
    });
    responses.push(workspace_policy_ok());

    let output = run_cli(
        &dir,
        &["config", "-w", "ws-demo", "--format", "json"],
        responses,
    );
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(body["schema"], "ws-ckpt-policy/v1");
    assert_eq!(body["local"]["auto_cleanup_keep"]["count"], 7);
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert!(stderr.contains("View may be stale"), "{stderr}");
    assert!(
        stderr.contains("preserving live in-memory policy"),
        "{stderr}"
    );
    assert!(stderr.contains("bad\\npolicy\\u{1b}[2J"), "{stderr}");
    assert!(!stderr.contains("bad\npolicy"), "{stderr}");
    assert!(!stderr.contains("\u{1b}[2J"), "{stderr}");
}

fn checkpoint_output(output: Output, exit: i32, status: &str, created: Value) -> Value {
    assert_eq!(output.status.code(), Some(exit), "{output:?}");
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(body["schema"], "ws-ckpt.checkpoint.v1");
    assert_eq!(body["status"], status);
    assert_eq!(body.get("created"), Some(&created));
    assert!(body["elapsed_secs"].is_number());
    body
}

#[test]
fn checkpoint_json_distinguishes_creation_skip_and_daemon_failures() {
    let dir = SocketDir::new();
    let args = ["checkpoint", "-w", "ws-demo", "-s", "snap", "--json"];
    let run = |response| run_cli_with_input(&dir, &args, vec![response], None);
    let ok = run(Response::CheckpointOk {
        snapshot_id: "snap".into(),
    });
    let body = checkpoint_output(ok, 0, "succeeded", json!(true));
    assert_eq!(body["snapshot_id"], "snap");

    let skip = run(Response::CheckpointSkipped {
        reason: "Empty workspace".into(),
    });
    let body = checkpoint_output(skip, 0, "skipped", json!(false));
    assert_eq!(body["reason"], "Empty workspace");
    assert!(body.get("snapshot_id").is_none());

    for (code, status, created) in [
        (
            ErrorCode::SnapshotAlreadyExists,
            "known_no_effect",
            json!(false),
        ),
        (
            ErrorCode::WriteLockConflict,
            "known_no_effect",
            json!(false),
        ),
        (ErrorCode::PermissionDenied, "known_no_effect", json!(false)),
        (ErrorCode::InternalError, "unknown", Value::Null),
    ] {
        let expected = format!("{code:?}");
        let output = run(Response::Error {
            code,
            message: "failed".into(),
        });
        let body = checkpoint_output(output, 1, status, created);
        assert_eq!(body["code"], expected);
        assert_eq!(body["message"], "failed");
    }
    let wrong = run(Response::CheckpointOk {
        snapshot_id: "other".into(),
    });
    assert_eq!(
        checkpoint_output(wrong, 1, "unknown", Value::Null)["code"],
        "UnexpectedResponse"
    );
}

#[test]
fn checkpoint_json_rejects_invalid_input_before_connecting() {
    let dir = SocketDir::new();
    for (args, exit, code) in [
        (
            vec!["-w", "ws-demo", "--metadata", "{"],
            1,
            "PreflightFailed",
        ),
        (vec!["-w", "ws-demo", "-s", "../bad"], 2, "PreflightFailed"),
        (vec!["-w", ""], 2, "PreflightFailed"),
        (vec!["-w", "ws-demo"], 1, "IpcError"),
    ] {
        let output = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
            .env("WS_CKPT_SOCKET", dir.0.join("missing.sock"))
            .args(["checkpoint", "--json"])
            .args(args)
            .output()
            .unwrap();
        let body = checkpoint_output(output, exit, "known_no_effect", json!(false));
        assert_eq!(body["code"], code);
        assert!(!body["message"].as_str().unwrap().is_empty());
    }
}

#[test]
fn guarded_checkpoint_still_reads_stdin_and_returns_evidence() {
    use ws_ckpt_common::{GuardedCheckpointEvidenceV2, GuardedCheckpointOutcomeV2};
    let dir = SocketDir::new();
    let op = json!({"ws_id":"ws-demo", "generation":vec![7;32], "checkpoint_id":"snap",
        "operation_digest":vec![3;32]});
    let evidence = GuardedCheckpointEvidenceV2 {
        ws_id: "ws-demo".into(),
        registered_path: "/workspace".into(),
        generation: WorkspaceGenerationTokenV2::from_bytes([7; 32]),
        checkpoint_id: "snap".into(),
        operation_digest: [3; 32],
        caller_uid: std::fs::metadata(&dir.0).unwrap().uid(),
        outcome: GuardedCheckpointOutcomeV2::Created {
            snapshot_id: "snap".into(),
        },
    };
    let output = run_cli_with_input(
        &dir,
        &["checkpoint", "--guarded", "--json", "-w", "ws-demo"],
        vec![Response::GuardedCheckpointV2Ok {
            evidence: evidence.clone(),
        }],
        Some(&op),
    );
    assert!(output.status.success(), "{output:?}");
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(body["schema"], "ws-ckpt.checkpoint.v1");
    assert_eq!(body["status"], "succeeded");
    assert_eq!(
        body["evidence"]["outcome"]["Created"]["snapshot_id"],
        "snap"
    );
    assert!(body.get("created").is_none());

    let result = run_cli_with_input(
        &dir,
        &[
            "checkpoint",
            "--guarded",
            "--json",
            "--result",
            "-w",
            "ws-demo",
        ],
        vec![Response::CheckpointEvidenceV2Ok {
            evidence: Some(evidence),
        }],
        Some(&op),
    );
    assert!(result.status.success(), "{result:?}");
    let receipt: Value = serde_json::from_slice(&result.stdout).unwrap();
    assert_eq!(receipt["status"], "result");
    assert_eq!(receipt["evidence"], body["evidence"]);
}

#[test]
fn rollback_json_reports_plain_success_preview_and_rejection() {
    let socket_dir = SocketDir::new();
    let args = ["rollback", "--json", "-w", "ws-abc123", "-s", "s1"];
    let output = run_cli(
        &socket_dir,
        &args,
        vec![Response::RollbackOk {
            from: "ws-abc123".into(),
            to: "s1".into(),
        }],
    );
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(body["schema"], "ws-ckpt.rollback.v1");
    assert_eq!(body["status"], "succeeded");
    assert_eq!(body["snapshot_id"], "s1");
    assert_eq!(body["workspace"], "ws-abc123");

    let output = run_cli(
        &socket_dir,
        &[
            "rollback",
            "--json",
            "--preview",
            "-w",
            "/workspace",
            "-s",
            "s1",
        ],
        vec![Response::RollbackPreviewOk {
            to: "s1".into(),
            changes: vec![],
        }],
    );
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(body["status"], "preview");
    assert_eq!(body["changes"], json!([]));

    for (code, expected) in [
        (ErrorCode::CwdOccupied, "known_no_effect"),
        (ErrorCode::DiskSpaceInsufficient, "known_no_effect"),
        (ErrorCode::InvalidPath, "known_no_effect"),
        (ErrorCode::WriteLockConflict, "known_no_effect"),
        (ErrorCode::PermissionDenied, "known_no_effect"),
        (ErrorCode::InternalError, "unknown"),
    ] {
        let code_name = format!("{code:?}");
        let output = run_cli_with_input(
            &socket_dir,
            &args,
            vec![Response::Error {
                code,
                message: code_name.clone(),
            }],
            None,
        );
        let body: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert!(!output.status.success());
        assert_eq!(body["status"], expected);
        assert_eq!(body["code"], code_name);
    }
}

#[test]
fn rollback_preview_requires_a_preview_reply() {
    let socket_dir = SocketDir::new();
    let args = ["rollback", "--preview", "-w", "ws-abc123", "-s", "s1"];
    let preview = run_cli(
        &socket_dir,
        &args,
        vec![Response::RollbackPreviewOk {
            to: "s1".into(),
            changes: vec![],
        }],
    );
    assert!(String::from_utf8_lossy(&preview.stdout).contains("No differences found."));

    let output = run_cli_with_input(
        &socket_dir,
        &args,
        vec![Response::DiffOk { changes: vec![] }],
        None,
    );
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert!(String::from_utf8_lossy(&output.stderr)
        .contains("unexpected response type while reading rollback preview"));
}

const CLEANUP_PREVIEW: [&str; 6] = ["cleanup", "-w", "ws-abc123", "--keep", "2", "--preview"];

#[test]
fn cleanup_preview_lists_a_bounded_selection() {
    let snapshot = |id: &str, secs| SnapshotRef {
        id: id.into(),
        created_at: chrono::DateTime::from_timestamp(secs, 0).unwrap(),
    };
    // Shown in local time, like `list`.
    let time = |secs| {
        chrono::DateTime::from_timestamp(secs, 0)
            .unwrap()
            .with_timezone(&chrono::Local)
            .format("%Y-%m-%d %H:%M:%S")
    };
    let preview = CleanupPreview {
        ws_id: "ws-abc123".into(),
        keep: 2,
        remove_count: 31,
        remove: vec![snapshot("old\x1b[2J", 0), snapshot("s2", 60)],
        retain_count: 2,
        oldest_retained: Some(snapshot("s3", 120)),
        pinned_count: 1,
        missing_count: 4,
    };
    let output = run_cli(
        &SocketDir::new(),
        &CLEANUP_PREVIEW,
        vec![Response::CleanupPreviewOk { preview }],
    );
    let stdout = String::from_utf8(output.stdout).unwrap();
    for line in [
        "no snapshots deleted".to_string(),
        "Would remove 31 snapshot(s)".into(),
        format!("  - old\\u{{1b}}[2J  {}", time(0)),
        format!("  - s2  {}", time(60)),
        "  ... and 29 newer snapshot(s)".into(),
        "Would keep 2 unpinned snapshot(s) (--keep 2)".into(),
        format!("  oldest kept: s3  {}", time(120)),
        "Skipped: 1 pinned (always kept), 4 missing".into(),
        "Cleanup selects them again when it runs.".into(),
    ] {
        assert!(stdout.contains(&line), "{line:?} not in {stdout}");
    }

    let empty = CleanupPreview {
        ws_id: "ws-abc123".into(),
        keep: 2,
        remove_count: 0,
        remove: vec![],
        retain_count: 0,
        oldest_retained: None,
        pinned_count: 0,
        missing_count: 0,
    };
    let output = run_cli(
        &SocketDir::new(),
        &CLEANUP_PREVIEW,
        vec![Response::CleanupPreviewOk { preview: empty }],
    );
    let stdout = String::from_utf8(output.stdout).unwrap();
    assert!(stdout.contains("Would remove 0 snapshot(s)"), "{stdout}");
    assert!(
        !stdout.contains("newer") && !stdout.contains("oldest"),
        "{stdout}"
    );
}

#[test]
fn cleanup_preview_requires_a_preview_reply() {
    for (reply, expected) in [
        (
            Response::CleanupOk {
                removed: vec!["s1".into()],
            },
            "unexpected response type while reading cleanup preview",
        ),
        (
            Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                message: "workspace not found: ws-abc123".into(),
            },
            "Cleanup preview failed [WorkspaceNotFound]",
        ),
    ] {
        let output = run_cli_with_input(&SocketDir::new(), &CLEANUP_PREVIEW, vec![reply], None);
        assert_eq!(output.status.code(), Some(1), "{output:?}");
        assert!(output.stdout.is_empty(), "{output:?}");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(stderr.contains(expected), "{stderr}");
    }
}

#[test]
fn cleanup_preview_never_falls_back_to_cleanup() {
    // An older daemon cannot decode the request and closes the connection.
    let socket_dir = SocketDir::new();
    let socket = socket_dir.0.join("ckpt.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    let daemon = std::thread::spawn(move || {
        let (mut stream, _) = listener.accept().unwrap();
        let mut len = [0; 4];
        stream.read_exact(&mut len).unwrap();
        let mut payload = vec![0; u32::from_le_bytes(len) as usize];
        stream.read_exact(&mut payload).unwrap();
        drop(stream);
        (decode_payload::<Request>(&payload).unwrap(), listener)
    });

    let output = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
        .env("WS_CKPT_SOCKET", &socket)
        .args(CLEANUP_PREVIEW)
        .output()
        .unwrap();

    let (request, listener) = daemon.join().unwrap();
    assert!(matches!(
        request,
        Request::CleanupPreview { workspace, keep: Some(2) } if workspace == "ws-abc123"
    ));
    listener.set_nonblocking(true).unwrap();
    assert_eq!(
        listener.accept().unwrap_err().kind(),
        std::io::ErrorKind::WouldBlock,
        "the CLI must not send a second request"
    );
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        stderr.contains("no snapshot was deleted") && stderr.contains("too old"),
        "{stderr}"
    );
}

#[test]
fn rollback_guarded_checks_protocol_and_uses_operation_evidence() {
    let socket_dir = SocketDir::new();
    let identity = |version| Response::WorkspaceIdentityV2Ok {
        protocol_version: version,
        ws_id: "ws-abc123".into(),
        registered_path: "/workspace".into(),
        generation: WorkspaceGenerationTokenV2::from_bytes([7; 32]),
    };
    let check = [
        "rollback",
        "--guarded",
        "--json",
        "--check",
        "-w",
        "/workspace",
    ];
    let output = run_cli(
        &socket_dir,
        &check,
        vec![identity(GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2)],
    );
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(body["status"], "compatible");
    assert_eq!(body["ws_id"], "ws-abc123");
    assert_eq!(body["diff_json"], true);

    let output = run_cli_with_input(&socket_dir, &check, vec![identity(99)], None);
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(!output.status.success());
    assert_eq!(body["status"], "error");
    assert!(body["message"]
        .as_str()
        .unwrap()
        .contains("protocol version 99"));

    let confirmation = json!({
        "ws_id": "ws-abc123",
        "generation": ([7_u8; 32]),
        "diff_digest": ([8_u8; 32]),
        "operation_id": "op-123",
        "operation_digest": ([9_u8; 32]),
    });
    let output = run_cli_with_input(
        &socket_dir,
        &[
            "rollback",
            "--guarded",
            "--json",
            "-w",
            "/workspace",
            "-s",
            "s1",
        ],
        vec![
            identity(GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2),
            Response::GuardedRollbackV2Rejected {
                code: GuardedRollbackRejectionCodeV2::DiffMismatch,
                message: "preview is stale".into(),
            },
        ],
        Some(&confirmation),
    );
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(!output.status.success());
    assert_eq!(body["status"], "known_no_effect");
    assert_eq!(body["code"], "DiffMismatch");

    let uid = std::fs::metadata(&socket_dir.0).unwrap().uid();
    let sample_evidence = |outcome: GuardedRollbackOutcomeV2| GuardedRollbackEvidenceV2 {
        ws_id: "ws-abc123".into(),
        registered_path: "/workspace".into(),
        expected_generation: WorkspaceGenerationTokenV2::from_bytes([7; 32]),
        target_snapshot_id: "s1".into(),
        expected_diff_digest: [8; 32],
        operation_id: "op-123".into(),
        operation_digest: [9; 32],
        caller_uid: uid,
        outcome,
    };

    let mut wrong_op = sample_evidence(GuardedRollbackOutcomeV2::Unknown {
        reason: "unverified peer diagnostic".into(),
    });
    wrong_op.operation_id = "op-other".into();

    let mut wrong_path = sample_evidence(GuardedRollbackOutcomeV2::Unknown {
        reason: "wrong path diagnostic".into(),
    });
    wrong_path.registered_path = "/other-workspace".into();

    let mut wrong_snapshot = sample_evidence(GuardedRollbackOutcomeV2::Unknown {
        reason: "wrong snapshot diagnostic".into(),
    });
    wrong_snapshot.target_snapshot_id = "s2".into();

    let contradictory_outcome = sample_evidence(GuardedRollbackOutcomeV2::Succeeded {
        resulting_generation: WorkspaceGenerationTokenV2::from_bytes([10; 32]),
    });

    let guarded_exec = [
        "rollback",
        "--guarded",
        "--json",
        "-w",
        "/workspace",
        "-s",
        "s1",
    ];
    for invalid_uncertain in [wrong_op, wrong_path, wrong_snapshot, contradictory_outcome] {
        let output = run_cli_with_input(
            &socket_dir,
            &guarded_exec,
            vec![
                identity(GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2),
                Response::GuardedRollbackV2Uncertain {
                    evidence: invalid_uncertain,
                },
            ],
            Some(&confirmation),
        );
        let body: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert!(!output.status.success());
        assert_eq!(body["status"], "unknown");
        assert_eq!(body["code"], "UnexpectedResponse");
    }

    for (outcome, expected_msg) in [
        (
            GuardedRollbackOutcomeV2::Started,
            "daemon could not confirm the rollback outcome",
        ),
        (
            GuardedRollbackOutcomeV2::Unknown {
                reason: "durable index save failed after switch".into(),
            },
            "durable index save failed after switch",
        ),
    ] {
        let output = run_cli_with_input(
            &socket_dir,
            &guarded_exec,
            vec![
                identity(GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2),
                Response::GuardedRollbackV2Uncertain {
                    evidence: sample_evidence(outcome),
                },
            ],
            Some(&confirmation),
        );
        let body: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert!(!output.status.success());
        assert_eq!(body["status"], "unknown");
        assert_eq!(body["code"], "UncertainOutcome");
        assert_eq!(body["message"], expected_msg);
    }

    let output = run_cli_with_input(
        &socket_dir,
        &[
            "rollback",
            "--guarded",
            "--json",
            "--result",
            "-w",
            "ws-abc123",
        ],
        vec![Response::GuardedRollbackEvidenceV2Ok { evidence: None }],
        Some(&confirmation),
    );
    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert!(output.status.success());
    assert_eq!(body["status"], "result");
    assert!(body["evidence"].is_null());
}

#[test]
fn status_and_snapshot_receipts_escape_controls() {
    let socket_dir = SocketDir::new();
    let id = "old\nname\t\u{1b}";
    let path = "/tmp/工作区\nnext\t\\tail";
    let status = || {
        vec![
            Response::StatusOk {
                report: StatusReport {
                    uptime_secs: 1,
                    workspaces: vec![WorkspaceInfo {
                        ws_id: "ws".into(),
                        path: path.into(),
                        snapshot_count: 1,
                    }],
                    fs_total_bytes: 0,
                    fs_used_bytes: 0,
                },
            },
            Response::WatcherHealthOk {
                workspaces_without_watcher: vec![],
                watcher_queue_overflows: 0,
            },
        ]
    };
    let output = run_cli(&socket_dir, &["status"], status());
    let stdout = String::from_utf8(output.stdout).unwrap();
    assert_eq!(
        stdout.lines().filter(|line| line.contains("/tmp/")).count(),
        1
    );
    assert!(stdout.contains(r"/tmp/工作区\nnext\t\\tail"), "{stdout:?}");
    let output = run_cli(&socket_dir, &["status", "--format", "json"], status());
    let json: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(json["workspaces"][0]["path"], path);

    let receipts = [
        (
            vec!["rollback", "-w", "ws", "-s", id],
            Response::RollbackOk {
                from: "ws".into(),
                to: id.into(),
            },
            r"✓ Rolled back workspace ws to snapshot: old\nname\t\u{1b}",
        ),
        (
            vec!["delete", "-s", id],
            Response::DeleteOk { target: id.into() },
            r"✓ Deleted: old\nname\t\u{1b}",
        ),
    ];
    for (args, response, expected) in receipts {
        let output = run_cli(&socket_dir, &args, vec![response]);
        let stdout = String::from_utf8(output.stdout).unwrap();
        assert_eq!(stdout.lines().count(), 2, "{stdout:?}");
        assert_eq!(
            stdout.lines().next().unwrap(),
            format!("\x1b[32m{expected}\x1b[0m")
        );
    }

    let preview = Response::RecoverPreviewOk {
        preview: RecoveryPreview {
            ws_id: Some("ws".into()),
            registration_path: path.into(),
            snapshot_count: 1,
            confirmation_digest: [0; 32],
        },
    };
    let warning = Response::RecoverWithWarning {
        workspace: path.into(),
        warning: "\nLeftover paths:\n- first\\npath\n- second\n\nInspect them before removal."
            .into(),
    };
    let expected =
        b"WARNING: Leftover paths:\n- first\\npath\n- second\n\nInspect them before removal.\n";
    let output = run_cli(
        &socket_dir,
        &["recover", "-w", "ws", "--force"],
        vec![preview.clone(), warning.clone()],
    );
    assert_eq!(output.stderr, expected);
    let output = run_cli(
        &socket_dir,
        &["recover", "--all", "--force"],
        vec![status().remove(0), preview.clone(), warning],
    );
    assert_eq!(output.stderr, expected);

    let legacy_warning = Response::RecoverWithWarning {
        workspace: path.into(),
        warning: "Leftover path: first\npath".into(),
    };
    let output = run_cli(
        &socket_dir,
        &["recover", "-w", "ws", "--force"],
        vec![preview, legacy_warning],
    );
    assert_eq!(output.stderr, b"WARNING: Leftover path: first\\npath\n");
}

#[test]
fn partial_recovery_returns_failure_for_a_workspace_and_a_batch() {
    let socket_dir = SocketDir::new();
    let preview = Response::RecoverPreviewOk {
        preview: RecoveryPreview {
            ws_id: Some("ws-test".into()),
            registration_path: "/workspace".into(),
            snapshot_count: 1,
            confirmation_digest: [0; 32],
        },
    };
    let failure = Response::Error {
        code: ErrorCode::InternalError,
        message: "Workspace files were restored. Run `ws-ckpt unregister -w ws-test` to finish."
            .into(),
    };
    let status = Response::StatusOk {
        report: StatusReport {
            uptime_secs: 1,
            workspaces: vec![
                WorkspaceInfo {
                    ws_id: "ws-test".into(),
                    path: "/workspace".into(),
                    snapshot_count: 1,
                },
                WorkspaceInfo {
                    ws_id: "ws-ok".into(),
                    path: "/other".into(),
                    snapshot_count: 0,
                },
            ],
            fs_total_bytes: 0,
            fs_used_bytes: 0,
        },
    };
    for (args, responses) in [
        (
            ["recover", "--force", "-w", "ws-test"].as_slice(),
            vec![preview.clone(), failure.clone()],
        ),
        (
            ["recover", "--force", "--all"].as_slice(),
            vec![
                status,
                preview,
                Response::RecoverPreviewOk {
                    preview: RecoveryPreview {
                        ws_id: Some("ws-ok".into()),
                        registration_path: "/other".into(),
                        snapshot_count: 0,
                        confirmation_digest: [0; 32],
                    },
                },
                failure,
                Response::RecoverOk {
                    workspace: "/other".into(),
                },
            ],
        ),
    ] {
        let output = run_cli_with_input(&socket_dir, args, responses, None);
        assert_eq!(output.status.code(), Some(1));
        let stdout = String::from_utf8(output.stdout).unwrap();
        let stderr = String::from_utf8(output.stderr).unwrap();
        assert!(stderr.contains("ws-ckpt unregister -w ws-test"), "{stderr}");
        if args.contains(&"--all") {
            assert!(stderr.contains("Recover failed for 1/2"), "{stderr}");
            assert_eq!(stdout, "Workspace recovered: /other\n");
        } else {
            assert!(stdout.is_empty(), "{stdout}");
        }
    }
}

/// The workspace and retained recovery paths reach the `unregister`
/// confirmation prompt and receipt escaped, so a newline, ESC or BEL in a
/// name cannot add or rewrite terminal lines (#13180).
#[test]
fn unregister_prompt_and_receipt_escape_paths() {
    let socket_dir = SocketDir::new();
    let workspace = "ws\ntitle\u{1b}]0;w2pwn\u{7}\\tail";
    let retained = "/var/tmp/retained\\path\n\u{1b}[31m".to_string();
    let ok = Response::UnregisterOk {
        workspace: workspace.into(),
        retained_paths: vec![retained.clone()],
    };

    // Without --force the path is first shown in the confirmation prompt.
    let output = run_cli_with_stdin(
        &socket_dir,
        &["unregister", "-w", workspace],
        vec![ok.clone()],
        Some(b"y\n"),
    );
    assert!(output.status.success(), "{output:?}");
    let stdout = String::from_utf8(output.stdout).unwrap();
    // The prompt shows the selector the CLI resolved, not the bare argument:
    // a relative path is anchored to the CLI's directory before it is shown.
    let resolved = std::env::current_dir()
        .unwrap()
        .join(workspace)
        .to_string_lossy()
        .to_string();
    assert_eq!(
        stdout.lines().next(),
        Some(
            format!(
                "Remove the registration for {} only if its live subvolume is missing. No data will be restored; snapshots, backups, and snapshot metadata are retained.",
                escape_terminal_text(&resolved)
            )
            .as_str()
        ),
        "{stdout:?}"
    );
    // The prompt, three receipt lines and the timing line.
    assert_eq!(stdout.lines().count(), 5, "{stdout:?}");
    assert!(String::from_utf8(output.stderr)
        .unwrap()
        .contains("Proceed? [y/N] "));

    let output = run_cli(
        &socket_dir,
        &["unregister", "-w", workspace, "--force"],
        vec![ok],
    );
    let stdout = String::from_utf8(output.stdout).unwrap();
    let mut lines = stdout.lines();
    assert_eq!(
        lines.next().unwrap(),
        format!(
            "Registration removed: {}. The live subvolume was missing; no data was restored.",
            escape_terminal_text(workspace)
        )
    );
    assert_eq!(
        lines.next().unwrap(),
        format!(
            "Retained recovery locations (if present): {}",
            escape_terminal_text(&retained)
        )
    );
    assert_eq!(
        lines.next().unwrap(),
        "Restore or create the workspace directory before running init again."
    );
    let timing = lines.next().unwrap();
    assert!(
        timing.starts_with("Completed in ") && timing.ends_with('s'),
        "{timing}"
    );
    assert_eq!(lines.next(), None);
    assert!(!stdout.chars().any(|c| c.is_control() && c != '\n'));
}

fn recovery_preview(ws_id: &str, registration_path: &str, snapshot_count: u32) -> Response {
    Response::RecoverPreviewOk {
        preview: RecoveryPreview {
            ws_id: Some(ws_id.into()),
            registration_path: registration_path.into(),
            snapshot_count,
            confirmation_digest: [0; 32],
        },
    }
}

/// A registered path reaches every `recover` line through
/// `escape_terminal_text`: the confirmation record, the batch listing and the
/// per-workspace failure diagnostics each stay on one line (#13320).
#[test]
fn recover_confirmation_escapes_registration_paths() {
    let socket_dir = SocketDir::new();
    let path = "/tmp/base/p4\n\tws";
    let escaped = escape_terminal_text(path);
    assert_eq!(escaped, r"/tmp/base/p4\n\tws");

    // Single workspace: the record is printed before the confirmation prompt.
    let output = run_cli_with_stdin(
        &socket_dir,
        &["recover", "-w", "ws"],
        vec![
            recovery_preview("ws", path, 1),
            Response::RecoverOk {
                workspace: "ws".into(),
            },
        ],
        Some(b"y\n"),
    );
    assert!(output.status.success(), "{output:?}");
    let stdout = String::from_utf8(output.stdout).unwrap();
    let mut lines = stdout.lines();
    assert_eq!(
        lines.next(),
        Some(format!("Workspace: {escaped} (1 snapshots)").as_str()),
        "{stdout:?}"
    );
    // One record line, four warning lines, the receipt and the timing line.
    assert_eq!(stdout.lines().count(), 7, "{stdout:?}");
    assert!(String::from_utf8(output.stderr)
        .unwrap()
        .contains("Proceed? [y/N] "));

    // Batch: the listing and both failure kinds name the path escaped. Two
    // registered workspaces share the hostile path so that each failure kind
    // is reported for it, and a healthy one sits between them.
    let info = |ws_id: &str, path: &str, snapshot_count: u32| WorkspaceInfo {
        ws_id: ws_id.into(),
        path: path.into(),
        snapshot_count,
    };
    let status = Response::StatusOk {
        report: StatusReport {
            uptime_secs: 1,
            workspaces: vec![
                info("ws", path, 1),
                info("ws-ok", "/other", 0),
                info("ws-again", path, 1),
            ],
            fs_total_bytes: 0,
            fs_used_bytes: 0,
        },
    };
    let output = run_cli_with_stdin(
        &socket_dir,
        &["recover", "--all"],
        vec![
            status,
            recovery_preview("ws", path, 1),
            recovery_preview("ws-ok", "/other", 0),
            recovery_preview("ws-again", path, 1),
            Response::Error {
                code: ErrorCode::InternalError,
                message: "unregister to finish".into(),
            },
            Response::RecoverOk {
                workspace: "/other".into(),
            },
            Response::WatcherHealthOk {
                workspaces_without_watcher: vec![],
                watcher_queue_overflows: 0,
            },
        ],
        Some(b"y\n"),
    );
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let stdout = String::from_utf8(output.stdout).unwrap();
    let stderr = String::from_utf8(output.stderr).unwrap();
    let listing = [
        "Recovering 3 workspace(s):".to_string(),
        format!("  {escaped} (1 snapshots)"),
        "  /other (0 snapshots)".to_string(),
        format!("  {escaped} (1 snapshots)"),
        "This will delete all snapshots and restore all workspaces to normal directories."
            .to_string(),
    ];
    for (line, expected) in stdout.lines().take(5).zip(listing) {
        assert_eq!(line, expected, "{stdout:?}");
    }
    // Four listing lines, four warning lines and the one success receipt.
    assert_eq!(stdout.lines().count(), 9, "{stdout:?}");
    assert!(
        stderr.contains(&format!(
            "\x1b[31mError [{:?}] recovering {escaped}: unregister to finish\x1b[0m",
            ErrorCode::InternalError
        )),
        "{stderr:?}"
    );
    assert!(
        stderr.contains(&format!("\x1b[33mUnexpected response for {escaped}\x1b[0m")),
        "{stderr:?}"
    );
}

fn status_with_forks() -> Vec<Response> {
    let workspaces: Vec<_> = ["ws-a", "ws-b"]
        .into_iter()
        .map(|id| WorkspaceInfo {
            ws_id: id.into(),
            path: format!("/{id}"),
            snapshot_count: 1,
        })
        .collect();
    // The provenance response need not follow the status report's order.
    let nodes = workspaces
        .iter()
        .rev()
        .map(|ws| WorkspaceTreeNode {
            ws_id: ws.ws_id.clone(),
            path: ws.path.clone(),
            snapshot_count: ws.snapshot_count as usize,
            source_ws_id: Some("ws-parent".into()),
            source_snapshot_id: Some(format!("base-{}", ws.ws_id)),
            source_registered: true,
            source_available: true,
            depth: 1,
            target: false,
            recovery_pending: false,
            reconnected_from: None,
            retained_at: None,
        })
        .collect();
    vec![
        Response::StatusOk {
            report: StatusReport {
                uptime_secs: 1,
                workspaces,
                fs_total_bytes: 0,
                fs_used_bytes: 0,
            },
        },
        Response::WatcherHealthOk {
            workspaces_without_watcher: vec![],
            watcher_queue_overflows: 0,
        },
        Response::WorkspaceListOk { nodes },
    ]
}

#[test]
fn status_prints_each_fork_source_immediately_after_its_workspace() {
    let output = run_cli(&SocketDir::new(), &["status"], status_with_forks());
    let stdout = String::from_utf8(output.stdout).unwrap();
    let mut lines = stdout.lines();
    assert!(lines.next().unwrap().contains("Daemon Status"), "{stdout}");
    assert!(lines.any(|line| line.contains("WORKSPACE")), "{stdout}");
    for id in ["ws-a", "ws-b"] {
        assert!(
            lines.any(|line| line.trim_start().starts_with(id)),
            "{stdout}"
        );
        assert_eq!(
            lines.next().unwrap().trim(),
            format!("from ws-parent/base-{id}"),
            "{stdout}"
        );
    }
}

/// Exercise both an older daemon without sidecars and one returning fork
/// provenance. Either path must terminate normally on a closed pipe (#13317).
#[test]
fn status_ends_the_pipeline_when_stdout_is_closed() {
    let mut legacy = status_with_forks();
    legacy.truncate(1);
    for responses in [legacy, status_with_forks()] {
        let output = run_cli_with_pipes(&SocketDir::new(), &["status"], responses, None, true);
        assert!(output.status.success(), "{output:?}");
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(!stderr.contains("panicked"), "{stderr}");
    }
}
