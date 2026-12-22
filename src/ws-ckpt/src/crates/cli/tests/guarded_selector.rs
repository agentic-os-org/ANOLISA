//! Guarded checks resolve the caller's registration without changing writes.
use std::io::{Read, Write};
use std::os::unix::{ffi::OsStrExt, fs::symlink, net::UnixListener};
use std::path::{Component, Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};
use ws_ckpt_common::{
    decode_payload, encode_frame, GuardedCheckpointRejectionCodeV2 as Code, Request, Response,
    WorkspaceGenerationTokenV2, GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2,
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "guard-sel-{}-{}",
            std::process::id(),
            NEXT.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir(&root).unwrap();
        for name in ["caller", "daemon", "caller/grel", "daemon/grel"] {
            std::fs::create_dir(root.join(name)).unwrap();
        }
        Self(root)
    }
    fn caller(&self) -> PathBuf {
        self.0.join("caller")
    }
    fn path(&self) -> String {
        self.caller()
            .join("grel")
            .into_os_string()
            .into_string()
            .unwrap()
    }
    fn run(
        &self,
        command: &str,
        cwd: &Path,
        selector: &str,
        mode: &str,
        input: Option<&str>,
        reply: impl FnOnce(&Request) -> Response,
    ) -> (Output, Option<Request>) {
        let mut child = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"));
        child
            .args([command, "--guarded", "--json", "-w", selector])
            .args(if mode.is_empty() { vec![] } else { vec![mode] })
            .current_dir(cwd);
        self.exchange(child, input, reply)
    }
    fn exchange(
        &self,
        mut command: Command,
        input: Option<&str>,
        reply: impl FnOnce(&Request) -> Response,
    ) -> (Output, Option<Request>) {
        let socket = self.0.join("mock.sock");
        let listener = UnixListener::bind(&socket).unwrap();
        listener.set_nonblocking(true).unwrap();
        let mut child = command
            .env("WS_CKPT_SOCKET", &socket)
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();
        if let Some(input) = input {
            child
                .stdin
                .as_mut()
                .unwrap()
                .write_all(input.as_bytes())
                .unwrap();
        }
        drop(child.stdin.take());
        let deadline = Instant::now() + Duration::from_secs(10);
        let request = loop {
            match listener.accept() {
                Ok((mut stream, _)) => {
                    stream
                        .set_read_timeout(Some(Duration::from_secs(10)))
                        .unwrap();
                    stream
                        .set_write_timeout(Some(Duration::from_secs(10)))
                        .unwrap();
                    let mut len = [0; 4];
                    stream.read_exact(&mut len).unwrap();
                    let len = u32::from_le_bytes(len);
                    assert!(len <= ws_ckpt_common::MAX_FRAME_SIZE);
                    let mut bytes = vec![0; len as usize];
                    stream.read_exact(&mut bytes).unwrap();
                    let request: Request = decode_payload(&bytes).unwrap();
                    stream
                        .write_all(&encode_frame(&reply(&request)).unwrap())
                        .unwrap();
                    break Some(request);
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    if child.try_wait().unwrap().is_some() {
                        break None;
                    }
                    if Instant::now() >= deadline {
                        child.kill().unwrap();
                        panic!("CLI timed out");
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(e) => panic!("accept: {e}"),
            }
        };
        drop(listener);
        std::fs::remove_file(socket).unwrap();
        (child.wait_with_output().unwrap(), request)
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        std::fs::remove_dir_all(&self.0).unwrap();
    }
}
fn rejected(code: Code) -> Response {
    Response::GuardedCheckpointV2Rejected {
        code,
        message: "strict registration rejected".into(),
    }
}
fn identity(path: &str) -> Response {
    Response::WorkspaceIdentityV2Ok {
        protocol_version: GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2,
        ws_id: "ws-123456".into(),
        registered_path: path.into(),
        generation: WorkspaceGenerationTokenV2::from_bytes([7; 32]),
    }
}
// Unlike an echo peer, this models the daemon's exact registered string.
fn strict_identity(request: &Request, expected: &str) -> Response {
    let Request::WorkspaceIdentityV2 { registration_path } = request else {
        panic!("unexpected request {request:?}")
    };
    let path = Path::new(registration_path);
    if registration_path.is_empty()
        || !path.is_absolute()
        || registration_path.as_bytes().contains(&0)
    {
        return Response::GuardedCheckpointV2Rejected {
            code: Code::InvalidRegistrationPath,
            message: "registration path must be a non-empty absolute path".into(),
        };
    }
    if path
        .components()
        .any(|c| matches!(c, Component::CurDir | Component::ParentDir))
    {
        return Response::GuardedCheckpointV2Rejected {
            code: Code::InvalidRegistrationPath,
            message: "registration path must not contain '.' or '..' components".into(),
        };
    }
    if registration_path != expected {
        return rejected(Code::WorkspaceNotFound);
    }
    identity(expected)
}
fn json(output: &Output) -> serde_json::Value {
    serde_json::from_slice(&output.stdout).expect("one JSON document")
}

#[test]
fn checkpoint_checks_caller_paths() {
    check_paths("checkpoint");
}
#[test]
fn rollback_checks_caller_paths() {
    check_paths("rollback");
}
fn check_paths(command: &str) {
    let f = Fixture::new();
    let expected = f.path();
    for selector in ["grel", "./grel", expected.as_str()] {
        let (out, request) = f.run(command, &f.caller(), selector, "--check", None, |r| {
            strict_identity(r, &expected)
        });
        assert!(out.status.success(), "{command} {selector}: {}", json(&out));
        assert!(
            matches!(request, Some(Request::WorkspaceIdentityV2 { registration_path }) if registration_path == expected)
        );
        assert_eq!(json(&out)["registered_path"], expected);
        assert_eq!(json(&out)["status"], "compatible");
        assert_eq!(json(&out)["ws_id"], "ws-123456");
    }
}
#[test]
fn registration_symlink_is_not_followed() {
    let f = Fixture::new();
    let link = f.caller().join("link");
    symlink(f.0.join("daemon/grel"), &link).unwrap();
    let expected = link.to_str().unwrap();
    for command in ["checkpoint", "rollback"] {
        let (out, _) = f.run(command, &f.caller(), "./link", "--check", None, |r| {
            strict_identity(r, expected)
        });
        assert!(out.status.success(), "{}", json(&out));
        assert_eq!(json(&out)["registered_path"], expected);
    }
}
#[test]
fn parent_components_remain_rejected() {
    let f = Fixture::new();
    for command in ["checkpoint", "rollback"] {
        for selector in [
            "../daemon/grel",
            &format!("{}/../daemon/grel", f.caller().display()),
        ] {
            let (out, request) = f.run(command, &f.caller(), selector, "--check", None, |r| {
                strict_identity(r, &f.path())
            });
            assert!(!out.status.success());
            assert_eq!(json(&out)["code"], "InvalidRegistrationPath");
            assert!(
                matches!(request, Some(Request::WorkspaceIdentityV2 { registration_path }) if registration_path.contains(".."))
            );
        }
    }
}
#[test]
fn checks_bind_reply_to_path_and_version() {
    let f = Fixture::new();
    for command in ["checkpoint", "rollback"] {
        for wrong_version in [false, true] {
            let (out, _) = f.run(command, &f.caller(), &f.path(), "--check", None, |_| {
                if wrong_version {
                    let mut response = identity(&f.path());
                    if let Response::WorkspaceIdentityV2Ok {
                        protocol_version, ..
                    } = &mut response
                    {
                        *protocol_version += 1;
                    }
                    response
                } else {
                    identity(f.0.join("daemon/grel").to_str().unwrap())
                }
            });
            assert!(!out.status.success());
            assert_eq!(json(&out)["status"], "error");
        }
    }
}
#[test]
fn non_utf8_cwd_fails_before_ipc() {
    let f = Fixture::new();
    let cwd = f.0.join(std::ffi::OsStr::from_bytes(b"bad-\xff"));
    std::fs::create_dir(&cwd).unwrap();
    std::fs::create_dir(f.0.join("bad-�")).unwrap();
    for command in ["checkpoint", "rollback"] {
        let (out, request) = f.run(command, &cwd, "grel", "--check", None, |_| {
            panic!("must not send unresolved selector")
        });
        assert!(request.is_none());
        assert!(!out.status.success());
        assert_eq!(json(&out)["code"], "PreflightFailed");
        assert_eq!(json(&out)["status"], "error");
    }
}
fn operation() -> String {
    serde_json::json!({"ws_id":"ws-123456", "generation":vec![7;32], "checkpoint_id":"guard-test", "operation_digest":vec![3;32]}).to_string()
}
#[test]
fn create_and_result_keep_workspace_ids() {
    let f = Fixture::new();
    for mode in ["", "--result"] {
        let (out, request) = f.run(
            "checkpoint",
            &f.caller(),
            "ws-123456",
            mode,
            Some(&operation()),
            |_| {
                if mode.is_empty() {
                    rejected(Code::InvalidCheckpointId)
                } else {
                    Response::CheckpointEvidenceV2Ok { evidence: None }
                }
            },
        );
        match request.unwrap() {
            Request::GuardedCheckpointV2 {
                ws_id,
                expected_generation,
                operation_digest,
                ..
            } if mode.is_empty() => {
                assert_eq!(ws_id, "ws-123456");
                assert_eq!(expected_generation.as_bytes(), &[7; 32]);
                assert_eq!(operation_digest, [3; 32]);
                assert_eq!(json(&out)["status"], "known_no_effect");
            }
            Request::CheckpointEvidenceV2 {
                ws_id,
                expected_generation,
                operation_digest,
                ..
            } if mode == "--result" => {
                assert_eq!(ws_id, "ws-123456");
                assert_eq!(expected_generation.as_bytes(), &[7; 32]);
                assert_eq!(operation_digest, [3; 32]);
                assert!(out.status.success());
                assert_eq!(json(&out)["status"], "result");
            }
            other => panic!("changed operation {other:?}"),
        }
        let (out, request) = f.run(
            "checkpoint",
            &f.caller(),
            &f.path(),
            mode,
            Some(&operation()),
            |_| panic!("ID mismatch before IPC"),
        );
        assert!(request.is_none());
        assert!(!out.status.success());
        assert_eq!(json(&out)["code"], "PreflightFailed");
    }
}

#[test]
fn absolute_spelling_and_check_ids_are_not_reinterpreted() {
    let f = Fixture::new();
    let dotted = format!("{}/./grel", f.caller().display());
    for command in ["checkpoint", "rollback"] {
        for selector in [dotted.as_str(), "ws-123456"] {
            let (out, request) = f.run(command, &f.caller(), selector, "--check", None, |r| {
                strict_identity(r, &f.path())
            });
            assert!(!out.status.success());
            assert!(
                matches!(request, Some(Request::WorkspaceIdentityV2 { registration_path }) if registration_path == selector)
            );
        }
    }
}

#[test]
fn unavailable_cwd_fails_before_ipc() {
    let f = Fixture::new();
    for command in ["checkpoint", "rollback"] {
        let cwd = f.0.join("removed");
        std::fs::create_dir(&cwd).unwrap();
        let mut child = Command::new("sh");
        child
            .arg("-c")
            .arg(r#"rmdir "$1" && shift && exec "$@""#)
            .arg("sh")
            .arg(&cwd)
            .arg(env!("CARGO_BIN_EXE_ws-ckpt"))
            .args([command, "--guarded", "--json", "--check", "-w", "grel"])
            .current_dir(&cwd);
        let (out, request) =
            f.exchange(child, None, |_| panic!("must not send unresolved selector"));
        assert!(request.is_none());
        assert!(!out.status.success());
        assert_eq!(json(&out)["code"], "PreflightFailed");
        assert_eq!(json(&out)["status"], "error");
    }
}

#[test]
fn checkpoint_checks_dot_selectors() {
    check_dot_selectors("checkpoint");
}

#[test]
fn rollback_checks_dot_selectors() {
    check_dot_selectors("rollback");
}

fn check_dot_selectors(command: &str) {
    let f = Fixture::new();
    let physical = std::fs::canonicalize(f.caller()).unwrap();
    // Starting through an alias must not discover a registration at the alias.
    let alias = f.0.join("alias");
    symlink(&physical, &alias).unwrap();
    for cwd in [&physical, &alias] {
        for (selector, expected) in [
            (".", physical.clone()),
            ("..", physical.parent().unwrap().to_path_buf()),
        ] {
            let expected = expected.to_str().unwrap();
            let (out, request) = f.run(command, cwd, selector, "--check", None, |r| {
                strict_identity(r, expected)
            });
            assert!(out.status.success(), "{command} {selector}: {}", json(&out));
            assert!(
                matches!(request, Some(Request::WorkspaceIdentityV2 { registration_path })
                if registration_path == expected)
            );
            assert_eq!(json(&out)["status"], "compatible");
            assert_eq!(json(&out)["registered_path"], expected);
            assert_eq!(json(&out)["schema"], format!("ws-ckpt.{command}.v1"));
        }
        let expected = physical.join("..").into_os_string().into_string().unwrap();
        let (out, request) = f.run(command, cwd, "./..", "--check", None, |r| {
            strict_identity(r, f.0.to_str().unwrap())
        });
        assert_eq!(out.status.code(), Some(1));
        assert!(
            matches!(request, Some(Request::WorkspaceIdentityV2 { registration_path })
            if registration_path == expected)
        );
        assert_eq!(json(&out)["status"], "error");
        assert_eq!(json(&out)["code"], "InvalidRegistrationPath");
        assert_eq!(
            json(&out)["message"],
            "registration path must not contain '.' or '..' components"
        );
        assert_eq!(json(&out)["schema"], format!("ws-ckpt.{command}.v1"));
    }
    // A physical path without an exact registration must remain not found,
    // even if the mock knows a registration at the alias spelling.
    let (out, request) = f.run(command, &alias, ".", "--check", None, |r| {
        strict_identity(r, alias.to_str().unwrap())
    });
    assert_eq!(out.status.code(), Some(1));
    assert!(
        matches!(request, Some(Request::WorkspaceIdentityV2 { registration_path })
        if registration_path == physical.to_str().unwrap())
    );
    assert_eq!(json(&out)["status"], "error");
    assert_eq!(json(&out)["code"], "WorkspaceNotFound");
}
