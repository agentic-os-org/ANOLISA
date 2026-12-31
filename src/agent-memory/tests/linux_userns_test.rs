//! Phase 2: Linux user-namespace mount strategy end-to-end test.
//!
//! These tests `unshare` the test process itself, which is destructive (a
//! whole-program one-shot operation), so we drive a child binary instead.

use std::path::Path;
use std::process::{Command, Output, Stdio};
use std::time::Duration;

use tempfile::tempdir;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};
use tokio::process::{ChildStdin, Command as TokioCommand};
use tokio::time::timeout;

fn binary() -> &'static str {
    env!("CARGO_BIN_EXE_agent-memory")
}

fn host_userns_supported() -> bool {
    // Most systems have unprivileged userns enabled in 5.x kernels, but some
    // distros (and Docker default seccomp) gate it. A 1-line probe with
    // /usr/bin/unshare avoids invoking our crate.
    Command::new("unshare")
        .args(["--user", "--map-root-user", "--mount", "--", "/bin/true"])
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .status()
        .map(|s| s.success())
        .unwrap_or(false)
}

fn mapping_denial_shim(dir: &Path) -> std::path::PathBuf {
    let source = dir.join("deny_userns_mapping.c");
    let library = dir.join("deny_userns_mapping.so");
    std::fs::write(&source, include_str!("fixtures/deny_userns_mapping.c")).unwrap();
    let output = Command::new("cc")
        .args(["-shared", "-fPIC", "-o"])
        .arg(&library)
        .arg(&source)
        .output()
        .expect("compile mapping denial shim");
    assert!(
        output.status.success(),
        "cc failed: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    library
}

fn init_with_mapping_denied(
    dir: &Path,
    strategy: &str,
    denied: &str,
    fake_unshare: bool,
) -> Output {
    let mut command = Command::new(binary());
    command
        .arg("init")
        .env("HOME", dir)
        .env("MEMORY_BASE_DIR", dir.join("store"))
        .env("MEMORY_SESSION_DIR", dir.join("sessions"))
        .env("USER_ID", "preflight")
        .env("MEMORY_MOUNT_STRATEGY", strategy)
        .env("AGENT_MEMORY_TEST_DENY_MAPPING", denied)
        .env("LD_PRELOAD", mapping_denial_shim(dir));
    if fake_unshare {
        command.env("AGENT_MEMORY_TEST_FAKE_UNSHARE", "1");
    } else {
        command.env_remove("AGENT_MEMORY_TEST_FAKE_UNSHARE");
    }
    command.output().expect("spawn init")
}

#[test]
fn auto_falls_back_when_mapping_is_denied() {
    // Simulate unshare succeeding even on CI hosts that prohibit userns.
    // The failed map write must be contained in the probe, not the CLI.
    for denied in ["setgroups", "uid_map", "gid_map"] {
        let tmp = tempdir().unwrap();
        let output = init_with_mapping_denied(tmp.path(), "auto", denied, true);
        assert!(
            output.status.success(),
            "{denied} stderr: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(
            tmp.path()
                .join("store/user-preflight/.anolisa/manifest.toml")
                .exists()
        );
    }
}

#[test]
fn forced_userns_still_fails_when_setgroups_is_denied() {
    let tmp = tempdir().unwrap();
    let output = init_with_mapping_denied(tmp.path(), "userns", "setgroups", true);
    assert!(!output.status.success());
    assert!(
        String::from_utf8_lossy(&output.stderr).contains("setgroups"),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(!tmp.path().join("store/user-preflight").exists());
}

#[test]
fn auto_falls_back_after_real_unshare_and_denied_mapping() {
    if !host_userns_supported() {
        eprintln!("skipping: unprivileged userns not available on this host");
        return;
    }
    for denied in ["setgroups", "uid_map", "gid_map"] {
        let tmp = tempdir().unwrap();
        let output = init_with_mapping_denied(tmp.path(), "auto", denied, false);
        assert!(
            output.status.success(),
            "{denied} stderr: {}",
            String::from_utf8_lossy(&output.stderr)
        );
        assert!(
            tmp.path()
                .join("store/user-preflight/.anolisa/manifest.toml")
                .exists()
        );
    }
}

#[test]
fn info_shows_userns_when_strategy_userns() {
    if !host_userns_supported() {
        eprintln!("skipping: unprivileged userns not available on this host");
        return;
    }

    let tmp = tempdir().unwrap();
    let out = Command::new(binary())
        .args(["info"])
        .env("MEMORY_BASE_DIR", tmp.path())
        .env("USER_ID", "alice")
        .env("MEMORY_MOUNT_STRATEGY", "userns")
        .env("MEMORY_SESSION_DIR", tmp.path().join("__sessions__"))
        .output()
        .expect("spawn info");
    assert!(
        out.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&out.stderr)
    );

    let stdout = String::from_utf8_lossy(&out.stdout);
    assert!(
        stdout.contains("mount strategy : linux-userns"),
        "got: {stdout}"
    );
    assert!(stdout.contains("entered userns : true"), "got: {stdout}");
    assert!(
        stdout.contains("/mnt/memory/user-alice"),
        "expected /mnt/memory/user-alice in:\n{stdout}"
    );
}

#[test]
fn info_falls_back_with_strategy_auto_if_userns_unavailable() {
    // We can't easily disable userns at test time. Just exercise the
    // command path with auto on Linux: depending on the host, it picks
    // userns (when available) or userland; both are acceptable.
    let tmp = tempdir().unwrap();
    let out = Command::new(binary())
        .args(["info"])
        .env("MEMORY_BASE_DIR", tmp.path())
        .env("USER_ID", "auto-tester")
        .env("MEMORY_MOUNT_STRATEGY", "auto")
        .env("MEMORY_SESSION_DIR", tmp.path().join("__sessions__"))
        .output()
        .expect("spawn info");
    assert!(
        out.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&out.stderr)
    );
    let s = String::from_utf8_lossy(&out.stdout);
    // Verify the info output distinguishes configured intent from actual strategy.
    assert!(
        s.contains("mount strategy :"),
        "missing actual strategy in:\n{s}"
    );
    assert!(
        s.contains("(configured: auto)"),
        "missing configured intent in:\n{s}"
    );
    // entered userns should be true or false — just check the field exists.
    assert!(
        s.contains("entered userns :"),
        "missing userns field in:\n{s}"
    );
}

#[test]
fn auto_prefers_userns_when_the_forced_strategy_works() {
    if !host_userns_supported() {
        eprintln!("skipping: unprivileged userns not available on this host");
        return;
    }
    let tmp = tempdir().unwrap();
    let run = |strategy: &str| {
        Command::new(binary())
            .arg("info")
            .env("MEMORY_BASE_DIR", tmp.path().join(strategy))
            .env("USER_ID", "available")
            .env("MEMORY_MOUNT_STRATEGY", strategy)
            .env("MEMORY_SESSION_DIR", tmp.path().join("sessions"))
            .output()
            .expect("spawn info")
    };
    if !run("userns").status.success() {
        eprintln!("skipping: this host cannot establish userns mounts");
        return;
    }
    let output = run("auto");
    assert!(
        output.status.success(),
        "stderr: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(stdout.contains("mount strategy : linux-userns"), "{stdout}");
    assert!(stdout.contains("entered userns : true"), "{stdout}");
}

/// Start the CLI with a preflight infrastructure failure.
fn inconclusive_probe_command(failure: &str, dir: &Path) -> Command {
    let mut command = if failure == "waitpid" {
        // dash resets SIGCHLD on exec; bash preserves the ignored disposition.
        let mut command = Command::new("/bin/bash");
        command
            .arg("-c")
            .arg("trap '' CHLD; exec \"$@\"")
            .arg("userns-test")
            .arg(binary());
        command
    } else {
        Command::new(binary())
    };
    command
        .env("HOME", dir)
        .env("MEMORY_BASE_DIR", dir.join("store"))
        .env("MEMORY_SESSION_DIR", dir.join("sessions"))
        .env("USER_ID", "preflight")
        .env("MEMORY_MOUNT_STRATEGY", "auto")
        .env("RUST_LOG", "warn")
        .env("LD_PRELOAD", mapping_denial_shim(dir))
        .env_remove("AGENT_MEMORY_TEST_FAIL_FORK")
        .env_remove("AGENT_MEMORY_TEST_PROBE_CHILD_FAILURE")
        .env_remove("AGENT_MEMORY_TEST_FAKE_UNSHARE")
        .env_remove("AGENT_MEMORY_TEST_DENY_MAPPING");
    match failure {
        "waitpid" => {}
        "fork" => {
            command.env("AGENT_MEMORY_TEST_FAIL_FORK", "1");
        }
        "signal" | "exit" | "unshare" => {
            command.env("AGENT_MEMORY_TEST_PROBE_CHILD_FAILURE", failure);
        }
        _ => panic!("unknown probe failure: {failure}"),
    }
    command
}

fn assert_preflight_failure_still_fails_closed(failure: &str, evidence: &str) {
    let tmp = tempdir().unwrap();
    let output = inconclusive_probe_command(failure, tmp.path())
        .arg("init")
        .env("AGENT_MEMORY_TEST_FAKE_UNSHARE", "1")
        .env("AGENT_MEMORY_TEST_DENY_MAPPING", "setgroups")
        .output()
        .expect("spawn init");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success(), "{failure}: {stderr}");
    assert!(stderr.contains(evidence), "{failure}: {stderr}");
    assert!(stderr.contains("setgroups"), "{failure}: {stderr}");
    assert!(stderr.contains("refusing to retry"), "{failure}: {stderr}");
    assert!(!tmp.path().join("store/user-preflight").exists());
}

#[test]
fn fork_failure_still_fails_closed_if_direct_mapping_is_denied() {
    assert_preflight_failure_still_fails_closed("fork", "fork userns preflight");
}

#[test]
fn ignored_sigchld_still_fails_closed_if_direct_mapping_is_denied() {
    assert_preflight_failure_still_fails_closed("waitpid", "wait for userns preflight");
}

#[test]
fn inconclusive_probe_child_still_fails_closed_if_direct_mapping_is_denied() {
    for (failure, evidence) in [
        ("signal", "userns preflight child terminated unexpectedly"),
        ("exit", "unexpected userns preflight exit 42"),
        ("unshare", "unshare userns preflight failed"),
    ] {
        assert_preflight_failure_still_fails_closed(failure, evidence);
    }
}

fn assert_auto_prefers_userns_when_preflight_is_inconclusive(failure: &str, evidence: &str) {
    if !host_userns_supported() {
        eprintln!("skipping: unprivileged userns not available on this host");
        return;
    }
    let tmp = tempdir().unwrap();
    let forced = Command::new(binary())
        .arg("info")
        .env("MEMORY_BASE_DIR", tmp.path().join("forced"))
        .env("USER_ID", "preflight")
        .env("MEMORY_MOUNT_STRATEGY", "userns")
        .env("MEMORY_SESSION_DIR", tmp.path().join("sessions"))
        .output()
        .expect("spawn forced userns info");
    if !forced.status.success() {
        eprintln!("skipping: this host cannot establish userns mounts");
        return;
    }

    let case_dir = tempdir().unwrap();
    let output = inconclusive_probe_command(failure, case_dir.path())
        .arg("info")
        .output()
        .expect("spawn auto info");
    let stderr = String::from_utf8_lossy(&output.stderr);
    let stdout = String::from_utf8_lossy(&output.stdout);
    assert!(output.status.success(), "{failure}: {stderr}");
    assert!(stderr.contains(evidence), "{failure}: {stderr}");
    assert!(
        stdout.contains("mount strategy : linux-userns"),
        "{failure}: {stdout}\n{stderr}"
    );
    assert!(
        stdout.contains("entered userns : true"),
        "{failure}: {stdout}"
    );
}

#[test]
fn auto_prefers_userns_when_preflight_fork_fails() {
    assert_auto_prefers_userns_when_preflight_is_inconclusive("fork", "fork userns preflight");
}

#[test]
fn auto_prefers_userns_when_sigchld_is_ignored() {
    assert_auto_prefers_userns_when_preflight_is_inconclusive(
        "waitpid",
        "wait for userns preflight",
    );
}

#[test]
fn auto_prefers_userns_when_probe_child_is_inconclusive() {
    for (failure, evidence) in [
        ("signal", "userns preflight child terminated unexpectedly"),
        ("exit", "unexpected userns preflight exit 42"),
        ("unshare", "unshare userns preflight failed"),
    ] {
        assert_auto_prefers_userns_when_preflight_is_inconclusive(failure, evidence);
    }
}

#[tokio::test]
async fn userns_data_roundtrip_through_mcp() {
    if !host_userns_supported() {
        eprintln!("skipping: unprivileged userns not available on this host");
        return;
    }

    let tmp = tempdir().unwrap();
    let mut child = TokioCommand::new(binary())
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .env("MEMORY_BASE_DIR", tmp.path())
        .env("USER_ID", "bob")
        .env("MEMORY_MOUNT_STRATEGY", "userns")
        .env("MEMORY_SESSION_DIR", tmp.path().join("__sessions__"))
        .spawn()
        .expect("spawn server");
    let stdout = child.stdout.take().unwrap();
    let mut stdin = child.stdin.take().unwrap();
    let mut reader = BufReader::new(stdout).lines();

    handshake(&mut reader, &mut stdin).await;

    // Write through MCP, then verify the data physically exists at the
    // host-side backing path: <base>/user-bob/notes/from_userns.md
    send(
        &mut stdin,
        &serde_json::json!({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "mem_write",
                "arguments": {
                    "path": "notes/from_userns.md",
                    "content": "user-namespace says hello"
                }
            }
        }),
    )
    .await;
    let _ = recv(&mut reader).await;

    drop(stdin);
    let _ = child.wait().await;

    let backing = tmp
        .path()
        .join("user-bob")
        .join("notes")
        .join("from_userns.md");
    let body = std::fs::read_to_string(&backing).expect("data should be on disk");
    assert_eq!(body, "user-namespace says hello");
}

// ---------- helpers (mini version of mcp_integration_test) ----------

async fn handshake(
    reader: &mut tokio::io::Lines<BufReader<tokio::process::ChildStdout>>,
    stdin: &mut ChildStdin,
) {
    send(
        stdin,
        &serde_json::json!({
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "userns-test", "version": "1.0"}
            }
        }),
    )
    .await;
    let _ = recv(reader).await;
    send(
        stdin,
        &serde_json::json!({
            "jsonrpc": "2.0",
            "method": "notifications/initialized"
        }),
    )
    .await;
}

async fn send(stdin: &mut ChildStdin, msg: &serde_json::Value) {
    let payload = serde_json::to_string(msg).unwrap();
    stdin.write_all(payload.as_bytes()).await.unwrap();
    stdin.write_all(b"\n").await.unwrap();
    stdin.flush().await.unwrap();
}

async fn recv(
    reader: &mut tokio::io::Lines<BufReader<tokio::process::ChildStdout>>,
) -> serde_json::Value {
    let line = timeout(Duration::from_secs(10), reader.next_line())
        .await
        .expect("timeout")
        .expect("io")
        .expect("eof");
    serde_json::from_str(&line).unwrap_or(serde_json::json!({}))
}
