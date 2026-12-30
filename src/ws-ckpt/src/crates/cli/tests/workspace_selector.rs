//! A workspace selector must name the caller's workspace, and only that one.
//! The daemon canonicalizes a relative selector in its own working directory,
//! so a name the CLI forwards unresolved can select a different workspace that
//! happens to share it there (#13179). A selector the CLI cannot turn into an
//! exact path must not be sent at all. `rollback --json`, which promises one
//! JSON document, reports that refusal through the document.

use std::collections::BTreeMap;
use std::ffi::OsStr;
use std::io::{Read, Write};
use std::os::unix::net::UnixListener;
use std::os::unix::prelude::OsStrExt as _;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use ws_ckpt_common::{decode_payload, encode_frame, ErrorCode, Request, Response};

struct TempRoot(PathBuf);

impl TempRoot {
    fn new(label: &str) -> Self {
        static NEXT_ID: AtomicUsize = AtomicUsize::new(0);
        let path = std::env::temp_dir().join(format!(
            "ws-ckpt-selector-{}-{label}-{}",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::Relaxed)
        ));
        let _ = std::fs::remove_dir_all(&path);
        std::fs::create_dir_all(&path).expect("temporary root");
        Self(path)
    }
}

impl Drop for TempRoot {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

/// What the daemon keeps: registered workspace paths with their snapshots, and
/// the directory it resolves a relative selector in.
struct Registry {
    daemon_cwd: PathBuf,
    snapshots: BTreeMap<PathBuf, Vec<String>>,
}

impl Registry {
    /// The daemon's lookup order for a path selector: the registered path,
    /// then the canonicalized selector. No workspace IDs are registered here.
    fn resolve(&self, selector: &str) -> Option<PathBuf> {
        let path = Path::new(selector);
        if self.snapshots.contains_key(path) {
            return Some(path.to_path_buf());
        }
        let candidate = if path.is_absolute() {
            path.to_path_buf()
        } else {
            self.daemon_cwd.join(path)
        };
        std::fs::canonicalize(candidate)
            .ok()
            .filter(|path| self.snapshots.contains_key(path))
    }

    fn delete(&mut self, workspace: Option<&str>, snapshot: &str) -> Response {
        let Some(selector) = workspace else {
            return Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                message: "a workspace selector is required".into(),
            };
        };
        let Some(path) = self.resolve(selector) else {
            return Response::Error {
                code: ErrorCode::WorkspaceNotFound,
                message: format!("workspace not found: {selector}"),
            };
        };
        let retained = self
            .snapshots
            .get_mut(&path)
            .expect("a resolved selector names a registered workspace");
        match retained.iter().position(|id| id == snapshot) {
            Some(index) => {
                retained.remove(index);
                Response::DeleteOk {
                    target: snapshot.into(),
                }
            }
            None => Response::Error {
                code: ErrorCode::SnapshotNotFound,
                message: format!("snapshot not found: {snapshot}"),
            },
        }
    }
}

/// Run `ws-ckpt` in `cwd` against a daemon that answers at most one request
/// through `registry`. Returns that request, `None` when the CLI exited
/// without contacting the daemon, and the CLI output.
fn run(
    registry: &mut Registry,
    socket: &Path,
    cwd: &Path,
    args: &[&str],
) -> (Option<Request>, Output) {
    run_child(registry, socket, || {
        Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
            .env("WS_CKPT_SOCKET", socket)
            .args(args)
            .current_dir(cwd)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap()
    })
}

/// Run `ws-ckpt` with a working directory that was removed while the process
/// was already in it, so the process can no longer name that directory.
fn run_from_removed_directory(
    registry: &mut Registry,
    socket: &Path,
    dir: &Path,
    args: &[&str],
) -> (Option<Request>, Output) {
    run_child(registry, socket, || {
        Command::new("sh")
            .arg("-c")
            .arg("cd \"$1\" && rmdir \"$1\" && shift && exec \"$@\"")
            .arg("sh")
            .arg(dir)
            .arg(env!("CARGO_BIN_EXE_ws-ckpt"))
            .env("WS_CKPT_SOCKET", socket)
            .args(args)
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap()
    })
}

fn run_child(
    registry: &mut Registry,
    socket: &Path,
    spawn: impl FnOnce() -> std::process::Child,
) -> (Option<Request>, Output) {
    let listener = UnixListener::bind(socket).unwrap();
    listener.set_nonblocking(true).unwrap();
    let mut child = spawn();

    let deadline = Instant::now() + Duration::from_secs(10);
    let request = loop {
        match listener.accept() {
            Ok((mut stream, _)) => {
                stream
                    .set_read_timeout(Some(Duration::from_secs(10)))
                    .unwrap();
                let mut len = [0u8; 4];
                stream.read_exact(&mut len).unwrap();
                let mut payload = vec![0u8; u32::from_le_bytes(len) as usize];
                stream.read_exact(&mut payload).unwrap();
                let request: Request = decode_payload(&payload).unwrap();
                let response = match &request {
                    Request::Delete {
                        workspace,
                        snapshot,
                        ..
                    } => registry.delete(workspace.as_deref(), snapshot),
                    other => panic!("unexpected request: {other:?}"),
                };
                stream.write_all(&encode_frame(&response).unwrap()).unwrap();
                break Some(request);
            }
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                if child.try_wait().unwrap().is_some() {
                    break None;
                }
                assert!(
                    Instant::now() < deadline,
                    "CLI neither sent a request nor exited"
                );
                std::thread::sleep(Duration::from_millis(5));
            }
            Err(e) => panic!("IPC accept failed: {e}"),
        }
    };
    // Later requests, such as the post-command health probe, find no listener.
    drop(listener);
    let _ = std::fs::remove_file(socket);
    (request, child.wait_with_output().unwrap())
}

/// Two directories named `relws` are registered: one under the CLI's working
/// directory and one under the daemon's. Both hold a snapshot called `s1`.
fn overlapping_workspaces(root: &TempRoot) -> (Registry, PathBuf, PathBuf, PathBuf) {
    let caller = root.0.join("caller");
    let daemon = root.0.join("daemon");
    for dir in [&caller, &daemon] {
        std::fs::create_dir_all(dir.join("relws")).unwrap();
    }
    let caller_ws = std::fs::canonicalize(caller.join("relws")).unwrap();
    let daemon_ws = std::fs::canonicalize(daemon.join("relws")).unwrap();
    let registry = Registry {
        daemon_cwd: std::fs::canonicalize(&daemon).unwrap(),
        snapshots: BTreeMap::from([
            (caller_ws.clone(), vec!["s1".to_string()]),
            (daemon_ws.clone(), vec!["s1".to_string(), "s2".to_string()]),
        ]),
    };
    (registry, caller, caller_ws, daemon_ws)
}

#[test]
fn relative_selectors_only_reach_the_cli_directory_workspace() {
    for selector in ["relws", "./relws"] {
        let root = TempRoot::new("relative");
        let (mut registry, caller, caller_ws, daemon_ws) = overlapping_workspaces(&root);
        let (request, output) = run(
            &mut registry,
            &root.0.join("ckpt.sock"),
            &caller,
            &["delete", "-w", selector, "-s", "s1"],
        );

        // The selector is the caller's own path before it leaves the CLI,
        // never the bare name the daemon would resolve in its directory. The
        // CLI keeps the argument text, so `./relws` keeps its `./`.
        let expected = std::fs::canonicalize(&caller)
            .unwrap()
            .join(selector)
            .to_string_lossy()
            .to_string();
        assert!(
            matches!(
                &request,
                Some(Request::Delete { workspace: Some(path), snapshot, .. })
                    if *path == expected && snapshot == "s1"
            ),
            "{selector}: {request:?}"
        );
        assert!(output.status.success(), "{selector}: {output:?}");
        // The caller's workspace lost exactly the named snapshot, and the
        // same-named workspace under the daemon's directory kept all of its
        // own.
        assert_eq!(
            registry.snapshots[&caller_ws],
            Vec::<String>::new(),
            "{selector}"
        );
        assert_eq!(registry.snapshots[&daemon_ws], ["s1", "s2"], "{selector}");
    }
}

#[test]
fn absolute_selector_still_names_its_workspace() {
    let root = TempRoot::new("absolute");
    let (mut registry, caller, caller_ws, daemon_ws) = overlapping_workspaces(&root);
    let daemon_selector = daemon_ws.to_str().unwrap();
    let (request, output) = run(
        &mut registry,
        &root.0.join("ckpt.sock"),
        &caller,
        &["delete", "-w", daemon_selector, "-s", "s2"],
    );

    assert!(
        matches!(
            &request,
            Some(Request::Delete { workspace: Some(path), snapshot, .. })
                if path == daemon_selector && snapshot == "s2"
        ),
        "{request:?}"
    );
    assert!(output.status.success(), "{output:?}");
    assert_eq!(registry.snapshots[&daemon_ws], ["s1"]);
    assert_eq!(registry.snapshots[&caller_ws], ["s1"]);
}

/// A working directory whose name is not valid UTF-8 cannot become a selector.
/// Next to it sits a registered workspace whose directory name differs only in
/// that byte, which is what a lossy conversion of the caller's path produces.
/// The CLI must refuse the selector, contact no daemon, and leave that other
/// workspace's snapshot alone.
#[cfg(target_os = "linux")]
#[test]
fn unrepresentable_directory_names_no_workspace() {
    let root = TempRoot::new("non-utf8");
    // Linux accepts both directory names; a lossy conversion turns the first
    // into the second.
    let caller = root.0.join(OsStr::from_bytes(b"dir-\xff"));
    let neighbour = root.0.join("dir-\u{fffd}");
    for dir in [&caller, &neighbour] {
        std::fs::create_dir_all(dir.join("relws")).unwrap();
    }
    let neighbour_ws = std::fs::canonicalize(neighbour.join("relws")).unwrap();
    let mut registry = Registry {
        daemon_cwd: std::fs::canonicalize(&root.0).unwrap(),
        snapshots: BTreeMap::from([(neighbour_ws.clone(), vec!["s1".to_string()])]),
    };

    let (request, output) = run(
        &mut registry,
        &root.0.join("ckpt.sock"),
        &caller,
        &["delete", "-w", "relws", "-s", "s1"],
    );

    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        request.is_none(),
        "no request may leave the CLI: {request:?}"
    );
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(stderr.contains("not valid UTF-8"), "{stderr}");
    assert!(output.stdout.is_empty(), "{output:?}");
    assert_eq!(registry.snapshots[&neighbour_ws], ["s1"]);
}

/// `rollback --json` promises one JSON document. A selector the CLI cannot
/// resolve is still refused before any request is sent, and the refusal is
/// reported through that document: `known_no_effect` for an execution, which
/// the CLI knows it did not start, and `error` for the read-only modes.
#[test]
fn rollback_json_reports_an_unresolvable_selector() {
    for (args, status) in [
        (
            vec!["rollback", "--json", "-w", "relws", "-s", "s1"],
            "known_no_effect",
        ),
        (
            vec!["rollback", "--json", "--preview", "-w", "relws", "-s", "s1"],
            "error",
        ),
        (
            vec!["rollback", "--json", "--guarded", "--check", "-w", "relws"],
            "error",
        ),
        (
            vec!["rollback", "--json", "--guarded", "--result", "-w", "relws"],
            "error",
        ),
    ] {
        let root = TempRoot::new("rollback-json");
        let caller = root.0.join("removed");
        std::fs::create_dir(&caller).unwrap();
        let mut registry = Registry {
            daemon_cwd: root.0.clone(),
            snapshots: BTreeMap::new(),
        };

        let (request, output) =
            run_from_removed_directory(&mut registry, &root.0.join("ckpt.sock"), &caller, &args);

        assert!(
            request.is_none(),
            "{args:?}: no request may leave the CLI: {request:?}"
        );
        assert_eq!(output.status.code(), Some(1), "{args:?}: {output:?}");
        let stdout: serde_json::Value = serde_json::from_slice(&output.stdout)
            .unwrap_or_else(|error| panic!("{args:?}: {error}: {output:?}"));
        assert_eq!(
            stdout["schema"], "ws-ckpt.rollback.v1",
            "{args:?}: {stdout}"
        );
        assert_eq!(stdout["status"], status, "{args:?}: {stdout}");
        assert_eq!(stdout["code"], "PreflightFailed", "{args:?}: {stdout}");
        assert!(
            stdout["message"].as_str().is_some_and(
                |message| message.contains("cannot resolve relative workspace \"relws\"")
            ),
            "{args:?}: {stdout}"
        );
    }
}

/// The same contract for a working directory whose name is not valid UTF-8.
#[cfg(target_os = "linux")]
#[test]
fn rollback_json_reports_an_unrepresentable_directory() {
    let root = TempRoot::new("non-utf8-json");
    let caller = root.0.join(OsStr::from_bytes(b"dir-\xff"));
    std::fs::create_dir_all(&caller).unwrap();
    let mut registry = Registry {
        daemon_cwd: std::fs::canonicalize(&root.0).unwrap(),
        snapshots: BTreeMap::new(),
    };

    let (request, output) = run(
        &mut registry,
        &root.0.join("ckpt.sock"),
        &caller,
        &["rollback", "--json", "-w", "relws", "-s", "s1"],
    );

    assert!(
        request.is_none(),
        "no request may leave the CLI: {request:?}"
    );
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    let stdout: serde_json::Value = serde_json::from_slice(&output.stdout)
        .unwrap_or_else(|error| panic!("{error}: {output:?}"));
    assert_eq!(stdout["schema"], "ws-ckpt.rollback.v1", "{stdout}");
    assert_eq!(stdout["status"], "known_no_effect", "{stdout}");
    assert_eq!(stdout["code"], "PreflightFailed", "{stdout}");
    assert!(
        stdout["message"]
            .as_str()
            .is_some_and(|message| message.contains("not valid UTF-8")),
        "{stdout}"
    );
}
