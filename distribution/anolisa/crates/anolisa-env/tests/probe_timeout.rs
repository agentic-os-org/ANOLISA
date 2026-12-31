//! Isolated end-to-end coverage for environment probe subprocesses.

#![cfg(unix)]

use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

use anolisa_env::EnvService;
use nix::sys::signal::{Signal, killpg};
use nix::unistd::Pid;
use serde_json::Value;

static NEXT_ID: AtomicU64 = AtomicU64::new(0);
const CHILD_FLAG: &str = "ANOLISA_ENV_PROBE_TEST_CHILD";

struct Fixture(PathBuf);

impl Fixture {
    fn new(uname: &str, ldd: &str) -> Self {
        let path = std::env::temp_dir().join(format!(
            "anolisa-env-probe-test-{}-{}",
            std::process::id(),
            NEXT_ID.fetch_add(1, Ordering::Relaxed)
        ));
        fs::create_dir(&path).expect("fixture directory");
        fs::write(path.join("alive"), "alive").expect("fixture sentinel");
        let bin = path.join("bin");
        fs::create_dir(&bin).expect("fixture bin");
        write_executable(&bin.join("uname"), uname);
        write_executable(&bin.join("ldd"), ldd);
        Self(path)
    }

    fn run(&self) -> Value {
        let result_path = self.0.join("result.json");
        let mut child = Command::new(std::env::current_exe().expect("test executable"))
            .args(["--exact", "probe_child", "--nocapture"])
            .env(CHILD_FLAG, "1")
            .env("ANOLISA_ENV_PROBE_RESULT", &result_path)
            .env("ANOLISA_ENV_PROBE_MARKER", self.0.join("descendant-marker"))
            .env("ANOLISA_ENV_PROBE_ALIVE", self.0.join("alive"))
            .env("PATH", self.0.join("bin"))
            .env("HOME", &self.0)
            .stdin(Stdio::null())
            .stdout(Stdio::null())
            .stderr(Stdio::null())
            .process_group(0)
            .spawn()
            .expect("spawn isolated probe");
        let deadline = Instant::now() + Duration::from_secs(12);
        let status = loop {
            if let Some(status) = child.try_wait().expect("wait for probe") {
                break status;
            }
            if Instant::now() >= deadline {
                // Probe subprocesses may run in their own process groups. The
                // fixture scripts also stop when this sentinel disappears, so
                // cleanup never signals an unverified or recycled probe PID.
                let _ = fs::remove_file(self.0.join("alive"));
                let _ = killpg(Pid::from_raw(child.id() as i32), Signal::SIGKILL);
                let _ = child.kill();
                let _ = child.wait();
                std::thread::sleep(Duration::from_secs(2));
                panic!("environment detection exceeded its deadline");
            }
            std::thread::sleep(Duration::from_millis(20));
        };
        assert!(status.success(), "probe child exited with {status}");
        serde_json::from_slice(&fs::read(result_path).expect("probe result"))
            .expect("valid probe result")
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}

fn write_executable(path: &Path, script: &str) {
    fs::write(path, format!("#!/bin/sh\n{script}\n")).expect("probe script");
    fs::set_permissions(path, fs::Permissions::from_mode(0o755)).expect("probe mode");
}

#[test]
fn probe_child() {
    if std::env::var_os(CHILD_FLAG).is_none() {
        return;
    }
    let facts = EnvService::detect_for("linux");
    let path = std::env::var_os("ANOLISA_ENV_PROBE_RESULT").expect("result path");
    fs::write(path, serde_json::to_vec(&facts).expect("serialize facts")).expect("write facts");
}

#[test]
fn successful_probes_preserve_kernel_and_stderr_libc() {
    let fixture = Fixture::new("printf '6.1.2\\n'", "printf 'musl libc\\n' >&2; exit 1");
    let facts = fixture.run();
    assert_eq!(facts["kernel"], "6.1.2");
    assert_eq!(facts["libc"], "musl");
}

#[test]
fn stalled_uname_returns_unknown_kernel() {
    let fixture = Fixture::new(STALLED_PROBE, "printf 'musl libc\\n' >&2");
    let facts = fixture.run();
    assert!(facts["kernel"].is_null());
    assert_eq!(facts["libc"], "musl");
}

#[test]
fn stalled_ldd_uses_existing_libc_fallback() {
    let fixture = Fixture::new("printf '6.1.2\\n'", STALLED_PROBE);
    let facts = fixture.run();
    assert_eq!(facts["kernel"], "6.1.2");
    assert_eq!(facts["libc"], "glibc");
}

#[test]
fn oversized_probe_output_uses_fallbacks() {
    let noisy = "i=0; while [ $i -lt 2048 ]; do printf '0123456789012345678901234567890123456789\\n'; i=$((i+1)); done";
    let fixture = Fixture::new(noisy, noisy);
    let facts = fixture.run();
    assert!(facts["kernel"].is_null());
    assert_eq!(facts["libc"], "glibc");
}

#[test]
fn oversized_ldd_stderr_uses_libc_fallback() {
    let noisy_stderr = "i=0; while [ $i -lt 2048 ]; do printf 'musl0123456789012345678901234567890123456789\\n' >&2; i=$((i+1)); done";
    let fixture = Fixture::new("printf '6.1.2\\n'", noisy_stderr);
    let facts = fixture.run();
    assert_eq!(facts["kernel"], "6.1.2");
    assert_eq!(facts["libc"], "glibc");
}

#[test]
fn descendant_holding_probe_pipe_cannot_block_detection() {
    let fixture = Fixture::new(
        "(i=0; while [ $i -lt 5 ] && [ -f \"$ANOLISA_ENV_PROBE_ALIVE\" ]; do /bin/sleep 1; i=$((i+1)); done; [ -f \"$ANOLISA_ENV_PROBE_ALIVE\" ] && printf leaked > \"$ANOLISA_ENV_PROBE_MARKER\") & printf '6.1.2\\n'",
        "printf 'musl libc\\n' >&2",
    );
    let facts = fixture.run();
    assert!(facts["kernel"].is_null());
    assert_eq!(facts["libc"], "musl");
    std::thread::sleep(Duration::from_secs(6));
    assert!(
        !fixture.0.join("descendant-marker").exists(),
        "probe descendant continued after detection returned"
    );
}

// The bound protects the test runner even if detection itself is broken.
const STALLED_PROBE: &str = "i=0; while [ $i -lt 15 ] && [ -f \"$ANOLISA_ENV_PROBE_ALIVE\" ]; do /bin/sleep 1; i=$((i+1)); done";
