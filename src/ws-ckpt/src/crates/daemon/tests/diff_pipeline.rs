//! Exercises the real diff pipeline with a fake btrfs, without a btrfs mount.
//!
//! This integration test has its own process because it replaces PATH. A
//! lock ensures each invocation sees the correct fake executable.

use std::os::unix::fs::PermissionsExt;
use std::path::Path;
use std::time::Duration;

use ws_ckpt_daemon::backends::btrfs_common::diff_between_snapshots;

static SHIM_LOCK: tokio::sync::Mutex<()> = tokio::sync::Mutex::const_new(());

struct FakeBtrfs {
    _dir: tempfile::TempDir,
    old_path: std::ffi::OsString,
}

impl FakeBtrfs {
    fn install(script: &str) -> Self {
        let dir = tempfile::tempdir().expect("create fake btrfs directory");
        let path = dir.path().join("btrfs");
        std::fs::write(&path, script).expect("write fake btrfs");
        std::fs::set_permissions(&path, std::fs::Permissions::from_mode(0o755))
            .expect("make fake btrfs executable");
        let old_path = std::env::var_os("PATH").unwrap_or_default();
        let mut paths = vec![dir.path().to_path_buf()];
        paths.extend(std::env::split_paths(&old_path));
        std::env::set_var("PATH", std::env::join_paths(paths).expect("join PATH"));
        Self {
            _dir: dir,
            old_path,
        }
    }
}

impl Drop for FakeBtrfs {
    fn drop(&mut self) {
        std::env::set_var("PATH", &self.old_path);
    }
}

struct EnvGuard {
    key: &'static str,
    old: Option<std::ffi::OsString>,
}

impl EnvGuard {
    fn set(key: &'static str, value: &std::ffi::OsStr) -> Self {
        let old = std::env::var_os(key);
        std::env::set_var(key, value);
        Self { key, old }
    }
}

impl Drop for EnvGuard {
    fn drop(&mut self) {
        match &self.old {
            Some(value) => std::env::set_var(self.key, value),
            None => std::env::remove_var(self.key),
        }
    }
}

#[tokio::test(flavor = "multi_thread")]
async fn environment_guard_restores_after_panic() {
    let _lock = SHIM_LOCK.lock().await;
    const KEY: &str = "CKPT_TEST_PID_FILE";
    let original = std::env::var_os(KEY);
    let _outer = EnvGuard::set(KEY, std::ffi::OsStr::new("original value"));
    let unwind = std::panic::catch_unwind(|| {
        let _inner = EnvGuard::set(KEY, std::ffi::OsStr::new("temporary value"));
        panic!("simulate test failure");
    });
    assert!(unwind.is_err());
    assert_eq!(
        std::env::var_os(KEY).as_deref(),
        Some(std::ffi::OsStr::new("original value"))
    );
    drop(_outer);
    assert_eq!(std::env::var_os(KEY), original);
}
#[tokio::test(flavor = "multi_thread")]
async fn drains_diagnostics_while_both_processes_run() {
    let _lock = SHIM_LOCK.lock().await;
    let _fake = FakeBtrfs::install(
        "#!/bin/sh\n\
         case \"$1\" in\n\
           send) /usr/bin/timeout 8 /usr/bin/head -c 2097152 /dev/zero >&2 && printf 'stream';;\n\
           receive) /usr/bin/head -c 2097152 /dev/zero >&2; /bin/cat >/dev/null; printf 'snapshot ./s uuid=abc transid=1\\nmkfile ./s/file.txt\\n';;\n\
         esac\n",
    );
    let result = tokio::time::timeout(
        Duration::from_secs(15),
        diff_between_snapshots(Path::new("from"), Path::new("to")),
    )
    .await
    .expect("the diff pipeline must not block on full diagnostic pipes");
    let entries = result.expect("pipeline should succeed");
    assert_eq!(entries.len(), 1);
    assert_eq!(entries[0].path, "file.txt");
}

#[tokio::test(flavor = "multi_thread")]
async fn sender_failure_retains_diagnostic() {
    let _lock = SHIM_LOCK.lock().await;
    let _fake = FakeBtrfs::install(
        "#!/bin/sh\n\
         case \"$1\" in\n\
           send) printf 'sender failed deliberately' >&2; exit 3;;\n\
           receive) /bin/cat >/dev/null;;\n\
         esac\n",
    );
    let result = diff_between_snapshots(Path::new("from"), Path::new("to")).await;
    let error = format!("{:#}", result.expect_err("send must fail"));
    assert!(error.contains("sender failed deliberately"), "{error}");
}

#[tokio::test(flavor = "multi_thread")]
async fn sender_failure_caps_large_diagnostics() {
    let _lock = SHIM_LOCK.lock().await;
    let _fake = FakeBtrfs::install(
        "#!/bin/sh\n\
         case \"$1\" in\n\
           send) printf 'diagnostic prefix' >&2; /usr/bin/head -c 131072 /dev/zero >&2; exit 3;;\n\
           receive) /bin/cat >/dev/null;;\n\
         esac\n",
    );
    let result = diff_between_snapshots(Path::new("from"), Path::new("to")).await;
    let error = format!("{:#}", result.expect_err("send must fail"));
    assert!(error.contains("diagnostic prefix"));
    assert!(error.contains("[truncated]"));
    assert!(error.len() < 66_000, "diagnostic should be bounded");
}

#[tokio::test(flavor = "multi_thread")]
async fn receiver_failure_stops_and_reaps_sender() {
    let _lock = SHIM_LOCK.lock().await;
    let pid_dir = tempfile::tempdir().expect("create pid directory");
    let pid_path = pid_dir.path().join("sender.pid");
    let _pid_file = EnvGuard::set("CKPT_TEST_PID_FILE", pid_path.as_os_str());
    let _fake = FakeBtrfs::install(
        "#!/bin/sh\n\
         case \"$1\" in\n\
           send) echo $$ > \"$CKPT_TEST_PID_FILE\"; exec /bin/sleep 8;;\n\
           receive) while [ ! -s \"$CKPT_TEST_PID_FILE\" ]; do /bin/sleep 0.01; done; exit 7;;\n\
         esac\n",
    );
    let result = tokio::time::timeout(
        Duration::from_secs(5),
        diff_between_snapshots(Path::new("from"), Path::new("to")),
    )
    .await
    .expect("receiver failure must not wait for a live sender");
    assert!(result.is_err());
    let pid = std::fs::read_to_string(pid_path).expect("sender recorded its pid");
    assert!(
        !Path::new("/proc").join(pid.trim()).exists(),
        "the sender must have been reaped before returning"
    );
}
