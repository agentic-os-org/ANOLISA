//! `ws-ckpt init` accepts only filesystem paths, refuses a plain missing path
//! locally, and still sends an interrupted initialization to the daemon.

use std::io::{Read, Write};
use std::os::unix::net::UnixListener;
use std::path::{Path, PathBuf};
use std::process::{Command, Output, Stdio};
use std::sync::atomic::{AtomicUsize, Ordering};
use std::time::{Duration, Instant};

use ws_ckpt_common::{decode_payload, encode_frame, Request, Response};

struct Sandbox {
    root: PathBuf,
    sockets: AtomicUsize,
}

impl Sandbox {
    fn new() -> Self {
        static NEXT_ID: AtomicUsize = AtomicUsize::new(0);
        let root = std::env::temp_dir().join(format!(
            "ws-ckpt-init-precheck-{}-{}",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::Relaxed)
        ));
        std::fs::create_dir(&root).unwrap();
        Self {
            root,
            sockets: AtomicUsize::new(0),
        }
    }

    /// Run `init` for `workspace` from a directory that holds no such entry.
    /// Returns the CLI output and the workspace the daemon stub received.
    fn init(&self, workspace: &str) -> (Output, Option<String>) {
        let socket: &Path = &self.root.join(format!(
            "init-{}.sock",
            self.sockets.fetch_add(1, Ordering::Relaxed)
        ));
        let listener = UnixListener::bind(socket).unwrap();
        listener.set_nonblocking(true).unwrap();
        let mut child = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
            .env("WS_CKPT_SOCKET", socket)
            .current_dir(&self.root)
            .args(["init", "-w", workspace])
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();

        let deadline = Instant::now() + Duration::from_secs(5);
        let mut request = None;
        loop {
            match listener.accept() {
                Ok((mut stream, _)) => {
                    stream
                        .set_read_timeout(Some(Duration::from_secs(5)))
                        .unwrap();
                    let mut len = [0; 4];
                    stream.read_exact(&mut len).unwrap();
                    let mut payload = vec![0; u32::from_le_bytes(len) as usize];
                    stream.read_exact(&mut payload).unwrap();
                    match decode_payload(&payload).unwrap() {
                        Request::Init { workspace: sent } => request = Some(sent),
                        _ => panic!("init sent a request other than Init"),
                    }
                    stream
                        .write_all(
                            &encode_frame(&Response::InitOk {
                                ws_id: "ws-abc123".into(),
                            })
                            .unwrap(),
                        )
                        .unwrap();
                    break;
                }
                Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                    if child.try_wait().unwrap().is_some() || Instant::now() >= deadline {
                        break;
                    }
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(e) => panic!("IPC accept failed: {e}"),
            }
        }
        drop(listener);
        (child.wait_with_output().unwrap(), request)
    }
}

impl Drop for Sandbox {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.root);
    }
}

#[test]
fn init_treats_a_bare_ws_name_as_a_caller_relative_path() {
    let sandbox = Sandbox::new();
    let workspace = sandbox.root.join("ws-abc123");
    std::fs::create_dir(&workspace).unwrap();

    let (output, request) = sandbox.init("ws-abc123");
    assert_eq!(
        request.as_deref(),
        Some(workspace.to_str().unwrap()),
        "the daemon must receive the caller's absolute path, not a registry ID"
    );
    assert!(output.status.success(), "{output:?}");
}

#[test]
fn init_sends_an_interrupted_initialization_to_the_daemon() {
    let sandbox = Sandbox::new();
    let backup = sandbox.root.join("bad.pre-init-bak");
    std::fs::create_dir(&backup).unwrap();
    std::fs::write(backup.join("data.txt"), "KEEP").unwrap();

    let original = sandbox.root.join("bad");
    let plain = original.to_str().unwrap().to_owned();
    for selector in [plain.clone(), format!("{plain}/")] {
        let (output, request) = sandbox.init(&selector);
        assert_eq!(request.as_deref(), Some(selector.as_str()));
        assert!(output.status.success(), "{output:?}");
    }
}

#[test]
fn init_refuses_a_plain_missing_path_before_the_daemon() {
    let sandbox = Sandbox::new();
    let missing = sandbox.root.join("missing");
    let (output, request) = sandbox.init(missing.to_str().unwrap());
    assert_eq!(request, None);
    assert!(!output.status.success(), "{output:?}");
    let stderr = String::from_utf8(output.stderr).unwrap();
    let expected = format!("path does not exist: {}", missing.display());
    assert!(stderr.contains(&expected), "{stderr}");
}
