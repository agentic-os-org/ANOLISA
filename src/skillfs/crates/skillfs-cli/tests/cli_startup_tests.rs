//! CLI startup-gate coverage for `--decision-command`.
//!
//! These tests run the actual `skillfs mount` binary so the early
//! validation gates can be observed end-to-end:
//!
//! * `--security` without `--decision-command` must reject the
//!   startup before any FUSE side effect runs.
//! * An empty / whitespace-only `--decision-command` must reject
//!   startup with a clear error.
//!
//! Running the real binary is the cheapest available signal: the CLI
//! parser plus the up-front error path is exactly what an operator
//! sees, and a unit test would only exercise the parser shape, not the
//! wiring in `cmd_mount`.

use std::path::Path;
use std::process::{Child, Command};
use std::time::Duration;

fn bin_path() -> &'static str {
    env!("CARGO_BIN_EXE_skillfs")
}

/// True when `path` is a live mountpoint per `/proc/mounts`. Authoritative
/// even for a dead FUSE endpoint (where `metadata()` would misbehave).
/// Delegates to the production byte-exact, escape-decoding matcher.
fn is_mounted(path: &Path) -> bool {
    use std::os::unix::ffi::OsStrExt;
    let Ok(mounts) = std::fs::read("/proc/mounts") else {
        return false;
    };
    skillfs_fuse::proc_mounts::mounts_contain_target(&mounts, path.as_os_str().as_bytes())
}

/// Bounded, best-effort force unmount: `fusermount3 -u`, then lazy `-z`, then
/// `umount -l`, retried until the path leaves `/proc/mounts` or the budget is
/// exhausted. Never panics.
fn force_unmount(path: &Path) {
    for _ in 0..50 {
        if !is_mounted(path) {
            return;
        }
        let mp = path.to_string_lossy();
        let _ = Command::new("fusermount3").args(["-u", &mp]).output();
        let _ = Command::new("fusermount3").args(["-u", "-z", &mp]).output();
        let _ = Command::new("umount").args(["-l", &mp]).output();
        std::thread::sleep(Duration::from_millis(100));
    }
    if is_mounted(path) {
        eprintln!("WARN: leaked SkillFS FUSE mount at {}", path.display());
    }
}

/// Stop a spawned `skillfs mount` child without leaking its FUSE mount.
///
/// `child.kill()` sends SIGKILL, which the binary cannot catch, so the FUSE
/// endpoint would survive under the (possibly workspace-rooted) mountpoint.
/// Instead send SIGTERM — the mount command unmounts cleanly on SIGTERM —
/// wait a bounded time for graceful exit, then force-unmount as a fallback
/// and SIGKILL to guarantee the child is reap-able by the caller.
fn stop_mount_child(child: &mut Child, mountpoint: &Path) {
    let pid = child.id().to_string();
    let _ = Command::new("kill").args(["-TERM", &pid]).status();
    for _ in 0..50 {
        if matches!(child.try_wait(), Ok(Some(_))) {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
    force_unmount(mountpoint);
    let _ = child.kill();
}

fn empty_source() -> tempfile::TempDir {
    let dir = tempfile::tempdir().expect("source tempdir");
    // Make the source path a real directory so the "Source directory
    // does not exist" gate is not the one that fires first.
    assert!(Path::new(dir.path()).is_dir());
    dir
}

#[test]
fn positional_mount_rejects_a_source_hidden_by_the_mountpoint() {
    let dir = tempfile::tempdir().unwrap();
    let mount = dir.path().join("outer");
    let source = mount.join("inner");
    std::fs::create_dir_all(&source).unwrap();
    std::os::unix::fs::symlink(&source, dir.path().join("alias")).unwrap();
    let runtime = dir.path().join("runtime");
    for (path, mode) in [("outer/inner", "--foreground"), ("alias", "--managed")] {
        let out = Command::new(bin_path())
            .current_dir(dir.path())
            .env("XDG_RUNTIME_DIR", &runtime)
            .args(["mount", path, "outer", mode])
            // Keep a regression from mounting over the fixture.
            .args(["--audit-log", "outer/inner/audit.jsonl"])
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(!out.status.success());
        assert!(stderr.contains("must not overlap"), "{stderr}");
        assert!(!runtime.exists());
        assert!(!is_mounted(&mount));
    }
}

#[test]
fn oversized_audit_queue_fails_before_startup() {
    let source = empty_source();
    let dir = tempfile::tempdir().unwrap();
    let output = Command::new(bin_path())
        .current_dir(dir.path())
        .arg("mount")
        .arg(source.path())
        .args(["mnt", "--foreground", "--audit-log", "audit.jsonl"])
        .args(["--log-file", "process.log", "--audit-queue-capacity"])
        .arg(usize::MAX.to_string())
        .output()
        .unwrap();
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert_eq!(output.status.code(), Some(2), "{stderr}");
    assert!(stderr.contains("--audit-queue-capacity"), "{stderr}");
    assert!(stderr.contains("65536"), "{stderr}");
    assert_eq!(dir.path().read_dir().unwrap().count(), 0);
}

#[test]
fn relative_skill_discover_root_fails_before_mount() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--skill-discover-root",
            "relative/skills",
        ])
        .output()
        .expect("invoke skillfs");

    assert!(!out.status.success(), "relative root must be rejected");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--skill-discover-root must be absolute"),
        "expected absolute-path error, got: {combined}"
    );
    assert!(!is_mounted(mount.path()), "validation must run before FUSE");
}

/// Connect to a control socket, send `ping`, and return the one-line
/// response. Proves the server is alive; the response is either a `pong`
/// or a `permission_denied` (the test binary may fail peer verification),
/// both of which carry the `schemaVersion` envelope.
fn probe_control_socket(path: &Path) -> Option<String> {
    request_control_socket(path, r#"{"schemaVersion":"1","method":"ping"}"#)
}

fn request_control_socket(path: &Path, request: &str) -> Option<String> {
    use std::io::{BufRead, BufReader, Write};
    use std::os::unix::net::UnixStream;
    let mut stream = UnixStream::connect(path).ok()?;
    stream.set_read_timeout(Some(Duration::from_secs(3))).ok()?;
    writeln!(stream, "{request}").ok()?;
    stream.flush().ok()?;
    let mut reader = BufReader::new(&stream);
    let mut response = String::new();
    match reader.read_line(&mut response) {
        Ok(n) if n > 0 => Some(response),
        _ => None,
    }
}

/// True when a control-socket response is an authenticated `pong` — proves
/// both that the server is alive AND that the connecting peer passed
/// verification. Requires the trusted peer to be the test binary itself.
fn response_is_authenticated_pong(resp: &str) -> bool {
    resp.contains("\"schemaVersion\"") && resp.contains("\"pong\":true")
}

/// Best-effort FUSE availability check for gating vs. failing. Mirrors the
/// process-level gate in scripts/test.sh.
fn fuse_available() -> bool {
    Path::new("/dev/fuse").exists()
        && Command::new("fusermount3")
            .arg("--version")
            .output()
            .map(|o| o.status.success())
            .unwrap_or(false)
}

/// The instance id the previous binary derived for a normalized
/// mountpoint — the sanitization of `instance_id_for` before the
/// leading-dash fix (map every non-`[a-zA-Z0-9_-]` to `-`, then take 24,
/// no stripping). Valid ids from that formula — anything not starting
/// with a dash — are the live upgrade surface: an old supervisor may be
/// holding exactly these state/pid file names when the binary is
/// upgraded, so the new derivation must keep them byte-identical.
fn legacy_instance_id(normalized: &Path) -> String {
    use std::collections::hash_map::DefaultHasher;
    use std::hash::{Hash, Hasher};
    let mut hasher = DefaultHasher::new();
    normalized.as_os_str().hash(&mut hasher);
    let hash = hasher.finish();
    let base: String = normalized
        .file_name()
        .map(|n| n.to_string_lossy().to_string())
        .unwrap_or_else(|| "root".to_string())
        .chars()
        .map(|c| {
            if c.is_ascii_alphanumeric() || c == '-' || c == '_' {
                c
            } else {
                '-'
            }
        })
        .take(24)
        .collect();
    let base = if base.is_empty() {
        "root".to_string()
    } else {
        base
    };
    format!("{base}-{hash:016x}")
}

/// Comma-separated file names under a runtime dir, for assertion
/// messages: shows exactly which instance ids the CLI materialized.
fn list_runtime_files(dir: &Path) -> String {
    match std::fs::read_dir(dir) {
        Ok(entries) => entries
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().into_owned())
            .collect::<Vec<_>>()
            .join(", "),
        Err(_) => "<unreadable>".to_string(),
    }
}

/// Path of the running test binary — used as the trusted peer so the
/// test's own probe connection authenticates and receives a real `pong`.
fn test_exe() -> String {
    std::env::current_exe()
        .expect("current_exe")
        .to_string_lossy()
        .into_owned()
}

/// Serializes tests that bind the OS-global default endpoint
/// `/run/user/<uid>/skillfs/control.sock`, which only one instance can hold
/// at a time. cargo runs tests in parallel threads, so without this two
/// default-endpoint tests would race for the same path.
static DEFAULT_ENDPOINT_LOCK: std::sync::Mutex<()> = std::sync::Mutex::new(());

#[test]
fn security_without_decision_command_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(
        !out.status.success(),
        "expected non-zero exit, stdout={} stderr={}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--security requires --decision-command")
            || combined.contains("--security requires"),
        "expected startup error message, got: {combined}"
    );
}

#[test]
fn decision_command_requires_security_after_config_merge() {
    let dir = tempfile::tempdir().unwrap();
    let config = dir.path().join("security.toml");
    std::fs::write(&config, "[decision]\ncommand = \"/bin/true\"\n").unwrap();
    for args in [
        ["--decision-command", "/bin/true"],
        ["--config", config.to_str().unwrap()],
    ] {
        // A missing source bounds the test if option validation regresses.
        let out = Command::new(bin_path())
            .current_dir(dir.path())
            .args(["mount", "missing", "mount"])
            .args(args)
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(!out.status.success());
        assert!(
            stderr.contains("--decision-command requires --security"),
            "{stderr}"
        );
        assert!(!stderr.contains("refresh controller enabled"), "{stderr}");
    }
}

#[test]
fn empty_decision_command_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--decision-command",
            "   ",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("invalid --decision-command"),
        "expected decision-command parse error, got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// Activation mode startup gates
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn activation_mode_file_without_security_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--activation-mode",
            "file",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--activation-mode file requires --security"),
        "expected activation-requires-security error, got: {combined}"
    );
}

fn write_decision_test_skill(skill_dir: &Path) {
    std::fs::create_dir_all(skill_dir).expect("create skill directory");
    std::fs::write(
        skill_dir.join("SKILL.md"),
        "---\nname: demo\ndescription: fixture\n---\n\nDecision fixture.\n",
    )
    .expect("write manifest");
}

fn spawn_decision_mount(source: &Path, mountpoint: &Path, provider: &str) -> Child {
    Command::new(bin_path())
        .arg("mount")
        .arg(source)
        .arg(mountpoint)
        .args(["--security", "--decision-command", provider])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs")
}

#[test]
fn categorized_in_place_decision_command_is_rejected_before_mount() {
    let source = empty_source();
    write_decision_test_skill(&source.path().join("category/demo"));
    let mut child = spawn_decision_mount(source.path(), source.path(), "false");
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    let rejected_before_mount = loop {
        if is_mounted(source.path()) || std::time::Instant::now() >= deadline {
            stop_mount_child(&mut child, source.path());
            break false;
        }
        if child.try_wait().expect("check mount process").is_some() {
            break true;
        }
        std::thread::sleep(Duration::from_millis(20));
    };
    let output = child.wait_with_output().expect("collect mount output");
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        rejected_before_mount && !output.status.success(),
        "{stderr}"
    );
    assert!(
        stderr.contains(
            "--in-place with --decision-command is unsupported on categorized skill sources"
        ),
        "{stderr}"
    );
    assert!(!is_mounted(source.path()));
}

#[test]
fn decision_command_mounts_separate_categorized_and_in_place_flat_sources() {
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot mount decision-command fixtures");
        return;
    }
    // DecisionCommand splits on whitespace. Keep the script path within
    // a temporary directory whose name can be passed as a single token.
    let provider_dir = tempfile::tempdir_in("/tmp").expect("provider directory");
    let provider_script = provider_dir.path().join("provider.sh");
    std::fs::write(
        &provider_script,
        r#"test -f "$2/SKILL.md" || exit 1
case "$1" in
    scan) exit 0 ;;
    resolve) printf '%s\n' '{"schemaVersion":1,"skillName":"demo","status":"pass","decision":"current"}' ;;
    *) exit 1 ;;
esac
"#,
    )
    .expect("write decision provider script");
    let provider = format!("/bin/sh {}", provider_script.display());
    for (relative_skill_dir, in_place) in [
        (Some("category/demo"), false),
        (Some("demo"), true),
        (None, true),
    ] {
        let source = empty_source();
        let separate_mount = tempfile::tempdir().expect("mount directory");
        if let Some(relative) = relative_skill_dir {
            write_decision_test_skill(&source.path().join(relative));
        }
        let mountpoint = if in_place {
            source.path()
        } else {
            separate_mount.path()
        };
        let mut child = spawn_decision_mount(source.path(), mountpoint, &provider);
        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        while !is_mounted(mountpoint)
            && child.try_wait().expect("check mount process").is_none()
            && std::time::Instant::now() < deadline
        {
            std::thread::sleep(Duration::from_millis(20));
        }
        let mounted = is_mounted(mountpoint);
        let manifest = match (relative_skill_dir, in_place) {
            (None, _) => "skill-discover/SKILL.md",
            (Some(_), true) => "demo/SKILL.md",
            (Some(_), false) => "skills/demo/SKILL.md",
        };
        let content = mounted.then(|| std::fs::read_to_string(mountpoint.join(manifest)));
        stop_mount_child(&mut child, mountpoint);
        let output = child.wait_with_output().expect("collect mount output");
        let logs = format!(
            "{}{}",
            String::from_utf8_lossy(&output.stdout),
            String::from_utf8_lossy(&output.stderr),
        );
        assert!(!is_mounted(mountpoint), "test mount leaked");
        assert!(mounted, "mount {relative_skill_dir:?} failed: {logs}");
        let content = content.expect("mount was ready").unwrap_or_else(|error| {
            panic!("read mounted {relative_skill_dir:?} manifest: {error}\n{logs}")
        });
        if relative_skill_dir.is_some() {
            assert!(content.contains("Decision fixture."), "{content}");
        }
    }
}

#[test]
fn activation_mode_file_with_decision_command_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--decision-command",
            "agent-sec-cli skill-ledger",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("mutually exclusive"),
        "expected dual-source conflict error, got: {combined}"
    );
}

#[test]
fn activation_mode_file_with_events_log_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let events_log = tempfile::NamedTempFile::new().expect("events log");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--events-log",
            events_log.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("not supported with --activation-mode file"),
        "expected events-log-not-supported error, got: {combined}"
    );
}

#[test]
fn events_log_inside_source_fails_startup() {
    // Sibling of the --audit-log / --activation-events-log gates: a security
    // event log inside the source tree makes every write observable by the
    // drift watcher and can overwrite a SKILL.md.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let inside = source.path().join("events.jsonl");
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--decision-command",
            "/bin/true",
            "--events-log",
            inside.to_str().unwrap(),
        ])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    // The gate rejects during validation, before the FUSE session starts, so
    // the child must exit promptly. If it is still alive the guard did not
    // fire (a regression would leave a live mount behind): tear it down and
    // fail.
    let mut status = None;
    for _ in 0..50 {
        match child.try_wait() {
            Ok(Some(s)) => {
                status = Some(s);
                break;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(e) => panic!("wait for skillfs: {e}"),
        }
    }
    let status = match status {
        Some(s) => s,
        None => {
            stop_mount_child(&mut child, mount.path());
            panic!("mount with an in-source --events-log must not start");
        }
    };
    assert!(
        !status.success(),
        "expected non-zero exit for an in-source log"
    );

    use std::io::Read;
    let mut stdout = String::new();
    let mut stderr = String::new();
    if let Some(mut out) = child.stdout.take() {
        let _ = out.read_to_string(&mut stdout);
    }
    if let Some(mut err) = child.stderr.take() {
        let _ = err.read_to_string(&mut stderr);
    }
    let combined = format!("{stdout}{stderr}");
    assert!(
        combined.contains("lies inside the SkillFS source root"),
        "expected the events-log source-tree rejection, got: {combined}"
    );
    assert!(
        !inside.exists(),
        "rejected startup must not create the log file"
    );
}

#[test]
fn events_log_dangling_symlink_into_source_fails_startup() {
    // Sibling of `events_log_inside_source_fails_startup`: an EXTERNAL
    // symlink whose target does not exist yet must not be validated by its
    // own (external) location. The later open(O_CREAT) would follow the
    // link and create the log inside the source tree, so
    // resolve_events_path follows the dangling link and the inside-source
    // guard must abort startup before any file is created.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let link_parent = tempfile::tempdir().expect("link parent tempdir");
    let link = link_parent.path().join("events-dangling.jsonl");
    let planted = source.path().join("planted-events.jsonl");
    std::os::unix::fs::symlink(&planted, &link).expect("create dangling symlink");
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--decision-command",
            "/bin/true",
            "--events-log",
            link.to_str().unwrap(),
        ])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    // The gate rejects during validation, before the FUSE session starts, so
    // the child must exit promptly. If it is still alive the guard did not
    // fire (a regression would leave a live mount behind): tear it down and
    // fail.
    let mut status = None;
    for _ in 0..50 {
        match child.try_wait() {
            Ok(Some(s)) => {
                status = Some(s);
                break;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(e) => panic!("wait for skillfs: {e}"),
        }
    }
    let status = match status {
        Some(s) => s,
        None => {
            stop_mount_child(&mut child, mount.path());
            panic!("mount with a symlinked in-source --events-log must not start");
        }
    };
    assert!(
        !status.success(),
        "expected non-zero exit for a dangling symlink into the source"
    );

    use std::io::Read;
    let mut stdout = String::new();
    let mut stderr = String::new();
    if let Some(mut out) = child.stdout.take() {
        let _ = out.read_to_string(&mut stdout);
    }
    if let Some(mut err) = child.stderr.take() {
        let _ = err.read_to_string(&mut stderr);
    }
    let combined = format!("{stdout}{stderr}");
    assert!(
        combined.contains("lies inside the SkillFS source root"),
        "expected the events-log source-tree rejection for the link target, got: {combined}"
    );
    assert!(
        !planted.exists(),
        "rejected startup must not create the link's target file"
    );
}

#[test]
fn events_log_hard_link_into_source_fails_startup() {
    // Hard links are the alias the containment guard cannot see: the external
    // name canonicalizes outside the source root, yet it is the same inode as
    // the file inside it, so an append through the external name rewrites the
    // source file. The writer must refuse the shared inode and abort startup.
    let source = empty_source();
    let manifest = source.path().join("SKILL.md");
    std::fs::write(&manifest, "# trusted manifest\n").expect("write the source file");
    let mount = tempfile::tempdir().expect("mount tempdir");
    let link_parent = tempfile::tempdir().expect("link parent tempdir");
    let link = link_parent.path().join("events.jsonl");
    std::fs::hard_link(&manifest, &link).expect("create the external hard link");

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--decision-command",
            "/bin/true",
            "--events-log",
            link.to_str().unwrap(),
        ])
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    // The gate rejects while the writer is opened, before the FUSE session
    // starts, so the child must exit promptly. If it is still alive the guard
    // did not fire (a regression would leave a live mount behind): tear it
    // down and fail.
    let mut status = None;
    for _ in 0..50 {
        match child.try_wait() {
            Ok(Some(s)) => {
                status = Some(s);
                break;
            }
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(e) => panic!("wait for skillfs: {e}"),
        }
    }
    let status = match status {
        Some(s) => s,
        None => {
            stop_mount_child(&mut child, mount.path());
            panic!("mount with a hard-linked in-source --events-log must not start");
        }
    };
    assert!(
        !status.success(),
        "expected non-zero exit for a hard link into the source"
    );

    use std::io::Read;
    let mut stdout = String::new();
    let mut stderr = String::new();
    if let Some(mut out) = child.stdout.take() {
        let _ = out.read_to_string(&mut stdout);
    }
    if let Some(mut err) = child.stderr.take() {
        let _ = err.read_to_string(&mut stderr);
    }
    let combined = format!("{stdout}{stderr}");
    assert!(
        combined.contains("hard links"),
        "expected the hard-link refusal, got: {combined}"
    );
    assert!(
        !is_mounted(mount.path()),
        "the refusal must happen before the FUSE session starts"
    );
    assert_eq!(
        std::fs::read(&manifest).expect("read the source file"),
        b"# trusted manifest\n",
        "a refused events log must not append to the source file it aliases"
    );
}

#[test]
fn invalid_activation_mode_value_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "auto",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("invalid --activation-mode"),
        "expected invalid mode error, got: {combined}"
    );
}

#[test]
fn config_activation_file_overridden_by_cli_off() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(&config_path, "[activation]\nmode = \"file\"\n").unwrap();

    // CLI --activation-mode off should override config file's "file".
    // Without --decision-command or --activation-mode file, --security
    // should fail asking for a source, NOT try to load activation files.
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "off",
            "--config",
            config_path.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    // When activation is off and no decision-command, should get the
    // "requires --decision-command or --activation-mode file" error,
    // proving the CLI off overrode the config's file.
    assert!(
        combined.contains("--security requires"),
        "expected security-requires error (proving CLI off overrode config file), got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// Activation events log startup gates (N3)
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn activation_events_log_without_security_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let log = tempfile::NamedTempFile::new().expect("log file");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--activation-events-log",
            log.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--activation-events-log") && combined.contains("requires --security"),
        "expected requires-security error, got: {combined}"
    );
}

#[test]
fn activation_events_log_without_activation_mode_file_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let log = tempfile::NamedTempFile::new().expect("log file");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--decision-command",
            "echo",
            "--activation-events-log",
            log.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--activation-events-log")
            && combined.contains("requires --activation-mode file"),
        "expected requires-activation-mode-file error, got: {combined}"
    );
}

#[test]
fn activation_events_log_with_decision_command_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let log = tempfile::NamedTempFile::new().expect("log file");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--decision-command",
            "echo",
            "--activation-events-log",
            log.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("mutually exclusive"),
        "expected mutually-exclusive error, got: {combined}"
    );
}

#[test]
fn activation_events_log_inside_source_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let log_path = source.path().join("events.jsonl");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-events-log",
            log_path.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("lies inside the SkillFS source root")
            || combined.contains("--activation-events-log"),
        "expected inside-source rejection, got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// Activation reload mode startup gates (A3)
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn reload_poll_without_notify_source_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-reload-mode",
            "poll",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains(
            "--activation-reload-mode poll requires --notify-socket or --activation-events-log"
        ),
        "expected reload-requires-trigger error, got: {combined}"
    );
}

#[test]
fn config_reload_poll_without_notify_source_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(
        &config_path,
        "[activation]\nmode = \"file\"\nreload = \"poll\"\n",
    )
    .unwrap();

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains(
            "--activation-reload-mode poll requires --notify-socket or --activation-events-log"
        ),
        "expected reload-requires-trigger error from config, got: {combined}"
    );
}

#[test]
fn reload_poll_without_security_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--activation-mode",
            "file",
            "--activation-reload-mode",
            "poll",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("requires --security"),
        "expected requires-security error, got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// A6/B1: Ledger backing root startup gates
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn ledger_backing_root_without_security_fails_startup() {
    // Don't pass --activation-mode file either (its own gate fires first).
    // Just pass --ledger-backing-root without --security; activation mode
    // stays off so the backing root's "requires --security" gate fires.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing = tempfile::tempdir().expect("backing tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--ledger-backing-root",
            backing.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root") && combined.contains("requires --security"),
        "expected requires-security error, got: {combined}"
    );
}

#[test]
fn ledger_backing_root_without_activation_mode_file_fails_startup() {
    // Pass --security --decision-command echo to satisfy the "security
    // requires a source" gate, then the backing root check fires for
    // activation_mode != File.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing = tempfile::tempdir().expect("backing tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--decision-command",
            "echo",
            "--ledger-backing-root",
            backing.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    // The backing root check fires: activation_mode != File.
    // But note: --decision-command is also present, so "mutually exclusive"
    // may fire instead. Both are acceptable — the point is startup is rejected.
    assert!(
        (combined.contains("--ledger-backing-root")
            && combined.contains("requires --activation-mode file"))
            || combined.contains("mutually exclusive"),
        "expected requires-activation-mode-file or mutually-exclusive error, got: {combined}"
    );
}

#[test]
fn ledger_backing_root_with_decision_command_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing = tempfile::tempdir().expect("backing tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--decision-command",
            "echo",
            "--ledger-backing-root",
            backing.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("mutually exclusive"),
        "expected mutually-exclusive error, got: {combined}"
    );
}

#[test]
fn ledger_backing_root_config_overridden_by_cli() {
    // Config has [ledger].backing_root = "/config/path".
    // CLI provides --ledger-backing-root /cli/path.
    // The CLI value should take precedence. We verify this by checking
    // that the CLI path appears in the startup error (not the config path).
    // The CLI path is inside source (which is a tempdir), so it should
    // be rejected with an inside-source/mount error.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(
        &config_path,
        "[activation]\nmode = \"file\"\n[ledger]\nbacking_root = \"/nonexistent/config/path\"\n",
    )
    .unwrap();

    // CLI provides a path inside source — should be rejected.
    let cli_backing = source.path().join("backing_root");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--config",
            config_path.to_str().unwrap(),
            "--ledger-backing-root",
            cli_backing.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    // The CLI path should be the one that's rejected, not the config path.
    assert!(
        combined.contains("backing root") && combined.contains("backing_root"),
        "expected CLI backing root path in error, got: {combined}"
    );
    assert!(
        !combined.contains("/nonexistent/config/path"),
        "config path should not appear when CLI overrides it, got: {combined}"
    );
}

#[test]
fn ledger_backing_root_inside_source_fails_before_mount() {
    // In non-in-place mode, backing root inside source is rejected.
    // (In non-in-place, source != mount, so inside-source is not the same
    // as inside-mount. But the backing root inside the source tree is
    // still a bad idea for in-place; here we test non-in-place where
    // backing root == source is allowed.)
    //
    // Instead, test that a backing root inside the mount path is rejected.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing_inside_mount = mount.path().join("backing_root");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--ledger-backing-root",
            backing_inside_mount.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("backing root") && combined.contains("mount path"),
        "expected inside-mount-path rejection, got: {combined}"
    );
    // The mount point should NOT have a backing_root directory created.
    assert!(
        !backing_inside_mount.exists(),
        "backing root dir should not be created when path check fails"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// #1262: PrivateTmp daemon-facing backing root / source gates
// ─────────────────────────────────────────────────────────────────────────────
//
// agent-sec-core.service runs with PrivateTmp=true, so a daemon-facing
// source or backing root under /tmp or /var/tmp is invisible to the
// daemon. SkillFS must fail fast at startup (before any mount / bind
// mount) rather than letting notify be rejected and activation time out.

/// A directory that is NOT under /tmp (tempfile defaults to /tmp). Rooted
/// at the crate's target dir so daemon-facing paths can be exercised with
/// a genuinely non-tmp canonical location.
fn non_tmp_dir() -> tempfile::TempDir {
    tempfile::Builder::new()
        .prefix("skillfs-nontmp-")
        .tempdir_in(env!("CARGO_TARGET_TMPDIR"))
        .expect("non-tmp tempdir")
}

/// A non-tmp directory short enough to hold a bindable control socket.
///
/// `sun_path` caps a socket address at 108 bytes on Linux. `non_tmp_dir()`
/// lives under `CARGO_TARGET_TMPDIR`, whose length follows the checkout path,
/// so a checkout nested a few directories deep overruns the cap and the child
/// exits with "path must be shorter than SUN_LEN". `/dev/shm` is outside the
/// /tmp and /var/tmp roots the PrivateTmp gate rejects and keeps the socket
/// address near 45 bytes wherever the repository is checked out. When
/// `/dev/shm` is missing or not writable it falls back to `non_tmp_dir()`.
fn non_tmp_socket_dir() -> tempfile::TempDir {
    tempfile::Builder::new()
        .prefix("skillfs-nontmp-")
        .tempdir_in("/dev/shm")
        .unwrap_or_else(|_| non_tmp_dir())
}

/// A collision-resistant leaf name (pid + nanosecond timestamp) so tests
/// that use a fixed parent directory (e.g. /tmp) never trip over a stale
/// path left behind by a previous manual run.
fn unique_leaf(prefix: &str) -> String {
    let nanos = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .map(|d| d.as_nanos())
        .unwrap_or(0);
    format!("{prefix}-{}-{}", std::process::id(), nanos)
}

/// Spawn the binary, let startup run briefly, then stop it cleanly and return
/// the combined stdout+stderr. Used for configs that pass the new gate and
/// would otherwise block on the FUSE mount. `mountpoint` must match the mount
/// path passed in `args` so the FUSE mount is always torn down (never leaked
/// under the workspace).
fn run_briefly(mountpoint: &Path, args: &[&str]) -> String {
    let mut child = Command::new(bin_path())
        .args(args)
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");
    std::thread::sleep(Duration::from_secs(1));
    stop_mount_child(&mut child, mountpoint);
    let out = child.wait_with_output().expect("wait for child");
    format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    )
}

#[test]
fn backing_root_under_tmp_fails_before_setup() {
    // --ledger-backing-root under /tmp with daemon-driven activation
    // (--notify-socket) must be rejected before any mount / bind mount.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    // Leaf need not exist; parent (/tmp) canonicalizes. Nothing is created.
    // Use a unique leaf so a stale dir from a prior run cannot skew the
    // "dir not created" assertion below.
    let backing = format!("/tmp/{}", unique_leaf("skillfs-privtmp-test-backing"));
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
            "--ledger-backing-root",
            &backing,
            "--trusted-peer-exe",
            bin_path(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true")
            && combined.contains("/run/user/$UID/")
            && combined.contains("/run/"),
        "expected PrivateTmp backing-root rejection, got: {combined}"
    );
    assert!(
        !Path::new(&backing).exists(),
        "backing root dir must not be created when the gate rejects it"
    );
}

#[test]
fn backing_root_under_var_tmp_fails_before_setup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing = format!("/var/tmp/{}", unique_leaf("skillfs-privtmp-test-backing"));
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-events-log",
            "/run/skillfs-privtmp-test-events.jsonl",
            "--ledger-backing-root",
            &backing,
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp backing-root rejection for /var/tmp, got: {combined}"
    );
}

#[test]
#[cfg(unix)]
fn backing_root_symlink_to_tmp_fails_before_setup() {
    // A backing root whose path shape is non-tmp but which symlinks to a
    // real /tmp directory must still be rejected. Without canonicalizing
    // the backing root itself, the parent-canonicalize + leaf shape check
    // would pass while LedgerBackingRoot::setup resolves the symlink and
    // hands the daemon a /tmp path it cannot see.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    // Real target directory under /tmp (must exist for canonicalize to
    // resolve the symlink through to it).
    let tmp_target = tempfile::tempdir().expect("tmp target");
    // Symlink lives under a non-tmp parent so the shape check alone passes.
    let parent = non_tmp_dir();
    let link = parent.path().join("backing-link");
    std::os::unix::fs::symlink(tmp_target.path(), &link).expect("create symlink");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
            "--ledger-backing-root",
            link.to_str().unwrap(),
            "--trusted-peer-exe",
            bin_path(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp rejection for symlinked backing root, got: {combined}"
    );
}

#[test]
fn fallback_source_under_tmp_fails_before_mount() {
    // Non-in-place mount, no backing root: the daemon-facing root falls
    // back to the source. A source under /tmp with a notify trigger must
    // be rejected with a message that points at --ledger-backing-root.
    let source = empty_source(); // tempfile => under /tmp
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("source")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true")
            && combined.contains("--ledger-backing-root")
            && combined.contains("/run/"),
        "expected PrivateTmp source-fallback rejection, got: {combined}"
    );
}

#[test]
fn mountpoint_under_tmp_not_rejected_when_source_is_non_tmp() {
    // Only the daemon-facing path (source/backing root) is guarded. A
    // plain agent-visible mountpoint under /tmp must NOT trip the new
    // PrivateTmp gate when the source is non-tmp. The mount may still fail
    // later for ordinary environment reasons, but the PrivateTmp error
    // must not fire.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir"); // under /tmp
    let combined = run_briefly(
        mount.path(),
        &[
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
        ],
    );
    assert!(
        !combined.contains("PrivateTmp=true"),
        "PrivateTmp gate must not fire for an agent-visible /tmp mountpoint \
         with a non-tmp source, got: {combined}"
    );
}

#[test]
fn non_tmp_daemon_facing_root_passes_gate() {
    // A non-tmp daemon-facing backing root keeps existing behavior: the
    // new gate does not fire. Using backing_root == source (a non-in-place
    // convenience that needs no bind mount) exercises the backing-root
    // branch without requiring CAP_SYS_ADMIN.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let combined = run_briefly(
        mount.path(),
        &[
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
            "--ledger-backing-root",
            source.path().to_str().unwrap(),
            "--trusted-peer-exe",
            bin_path(),
        ],
    );
    assert!(
        !combined.contains("PrivateTmp=true")
            && !combined.contains("resolves under /tmp")
            && !combined.contains("authenticated live-source resolver"),
        "PrivateTmp gate must not fire for a non-tmp backing root, got: {combined}"
    );
}

#[test]
fn activation_events_log_under_tmp_fails_before_mount() {
    // The daemon tails the activation events log, so it is a daemon-facing
    // transport path. A non-tmp source/mount with the events log under /tmp
    // must still be rejected, naming --activation-events-log.
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let events_log = format!("/tmp/{}", unique_leaf("skillfs-privtmp-test-events.jsonl"));
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-events-log",
            &events_log,
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--activation-events-log")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("agent-sec-core.service")
            && combined.contains("PrivateTmp=true")
            && combined.contains("/run/"),
        "expected PrivateTmp events-log rejection, got: {combined}"
    );
}

#[test]
fn activation_events_log_under_var_tmp_fails_before_mount() {
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let events_log = format!(
        "/var/tmp/{}",
        unique_leaf("skillfs-privtmp-test-events.jsonl")
    );
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-events-log",
            &events_log,
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--activation-events-log")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp events-log rejection for /var/tmp, got: {combined}"
    );
}

#[test]
#[cfg(unix)]
fn activation_events_log_symlink_to_tmp_fails_before_mount() {
    // A non-tmp events-log path that symlinks to a real /tmp file resolves
    // (via canonicalize) to a PrivateTmp-invisible path and must be
    // rejected, mirroring the backing-root symlink handling.
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let tmp_target = tempfile::NamedTempFile::new().expect("tmp target file"); // /tmp
    let parent = non_tmp_dir();
    let link = parent.path().join("events-link.jsonl");
    std::os::unix::fs::symlink(tmp_target.path(), &link).expect("create symlink");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-events-log",
            link.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--activation-events-log")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp rejection for symlinked events log, got: {combined}"
    );
}

#[test]
fn notify_socket_under_tmp_fails_before_mount() {
    // The daemon owns the notify socket, so it is daemon-facing. A non-tmp
    // source/mount with the notify socket under /tmp must be rejected,
    // naming --notify-socket.
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let socket = format!("/tmp/{}", unique_leaf("skillfs-privtmp-test.sock"));
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            &socket,
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--notify-socket")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("agent-sec-core.service")
            && combined.contains("PrivateTmp=true")
            && combined.contains("/run/"),
        "expected PrivateTmp notify-socket rejection, got: {combined}"
    );
}

#[test]
fn non_tmp_transport_paths_pass_gate() {
    // Non-tmp events log AND non-tmp notify socket keep existing behavior:
    // the PrivateTmp gate does not fire.
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let events_dir = non_tmp_dir();
    let events_log = events_dir.path().join("events.jsonl");
    let combined = run_briefly(
        mount.path(),
        &[
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-events-log",
            events_log.to_str().unwrap(),
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
        ],
    );
    assert!(
        !combined.contains("PrivateTmp=true") && !combined.contains("resolves under /tmp"),
        "PrivateTmp gate must not fire for non-tmp transport paths, got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// #1262: PrivateTmp daemon-facing control-plane gates
// ─────────────────────────────────────────────────────────────────────────────
//
// The resolver control plane is daemon-facing too: the daemon connects to
// the control socket and the resolver opens the physical live source. With
// PrivateTmp=true the daemon cannot see /tmp or /var/tmp, so a control-plane
// source fallback, backing root, or explicit socket under those roots must
// fail fast — even when notify / events-log are not configured.

#[test]
fn control_plane_only_source_under_tmp_fails_before_mount() {
    // Control plane enabled via a trusted peer (default endpoint, no
    // explicit socket) and no backing root: the resolver's live root falls
    // back to the source. A source under /tmp must be rejected, pointing at
    // --ledger-backing-root, even though notify/events-log are absent.
    let source = empty_source(); // under /tmp
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("source")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true")
            && combined.contains("--ledger-backing-root"),
        "expected PrivateTmp source-fallback rejection for control plane, got: {combined}"
    );
}

#[test]
fn control_plane_backing_root_under_tmp_fails_before_setup() {
    // Control plane enabled with a backing root under /tmp must be rejected
    // before any bind mount, naming --ledger-backing-root.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing = format!("/tmp/{}", unique_leaf("skillfs-privtmp-cp-backing"));
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--trusted-peer-exe",
            &test_exe(),
            "--ledger-backing-root",
            &backing,
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp backing-root rejection for control plane, got: {combined}"
    );
    assert!(
        !Path::new(&backing).exists(),
        "backing root dir must not be created when the gate rejects it"
    );
}

#[test]
fn control_socket_under_tmp_fails_before_mount() {
    // An explicit --control-socket under /tmp is daemon-facing: the daemon
    // connects to it with PrivateTmp=true and could not see it. The source
    // is non-tmp so the socket path is the one that trips the gate.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let socket = format!("/tmp/{}", unique_leaf("skillfs-privtmp-control.sock"));
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            &socket,
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true")
            && combined.contains("/run/"),
        "expected PrivateTmp control-socket rejection, got: {combined}"
    );
    assert!(
        !Path::new(&socket).exists(),
        "control socket must not be bound on a rejected startup"
    );
}

#[test]
#[cfg(unix)]
fn control_socket_relative_path_on_unsafe_cwd_fails_startup() {
    // A relative --control-socket is served from the cwd: a multi-level
    // relative path must validate the REAL ancestor chain — the cwd and
    // everything above it — not just the literal relative components. With
    // the child's cwd inside a world-writable directory the ancestor
    // policy rejects the mount; the PrivateTmp gate passes because the cwd
    // is outside /tmp and /var/tmp.
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let unsafe_cwd = non_tmp_dir();
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(unsafe_cwd.path(), std::fs::Permissions::from_mode(0o0777))
        .expect("open up the cwd");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            "sub/deeper/control.sock",
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .current_dir(unsafe_cwd.path())
        .output()
        .expect("invoke skillfs");
    assert!(
        !out.status.success(),
        "expected non-zero exit for a multi-level relative socket on an unsafe cwd"
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("group/other writable"),
        "expected the ancestor-writability rejection, got: {combined}"
    );
}

#[test]
#[cfg(unix)]
fn control_socket_bare_relative_name_tightens_unsafe_cwd() {
    // A bare relative socket name (`control.sock`) has no parent component
    // and lives directly in the cwd, which is therefore the socket parent.
    // The old code returned Ok for an empty parent, silently skipping every
    // check. Now the real location participates in the same policy as an
    // absolute path: a world-writable cwd is either tightened to 0700
    // (when the ancestor chain above it is acceptable) or the mount is
    // rejected with the ancestor error. Binding with the cwd still
    // world-writable is the one forbidden outcome.
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let unsafe_cwd = non_tmp_dir();
    use std::os::unix::fs::PermissionsExt;
    std::fs::set_permissions(unsafe_cwd.path(), std::fs::Permissions::from_mode(0o0777))
        .expect("open up the cwd");

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            "control.sock",
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .current_dir(unsafe_cwd.path())
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("invoke skillfs");

    // Give the child time to reach the socket setup: gate, tighten-or-
    // reject, and (if tightened) the bind and FUSE session. Under the full
    // suite's parallel load the child's own startup can take seconds, so
    // wait generously before tearing it down; the security outcome is
    // already decided by the time the mount starts.
    for _ in 0..200 {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(e) => panic!("wait for skillfs: {e}"),
        }
    }
    let mut stdout = String::new();
    let mut stderr = String::new();
    if child.try_wait().ok().flatten().is_none() {
        stop_mount_child(&mut child, mount.path());
    }
    use std::io::Read;
    if let Some(mut out) = child.stdout.take() {
        let _ = out.read_to_string(&mut stdout);
    }
    if let Some(mut err) = child.stderr.take() {
        let _ = err.read_to_string(&mut stderr);
    }
    let status = child.wait().expect("wait for skillfs child");
    let combined = format!("{stdout}{stderr}\n[child status: {status}]");

    let mode = std::fs::metadata(unsafe_cwd.path())
        .expect("stat the child's cwd")
        .permissions()
        .mode()
        & 0o777;
    assert!(
        mode == 0o700 || combined.contains("socket ancestor"),
        "an unsafe cwd must be tightened (mode 0700) or the bind rejected \
         with the ancestor error, got mode {mode:o} and output: {combined}"
    );
}

#[test]
#[cfg(unix)]
fn control_socket_parent_created_0700_under_permissive_umask() {
    // Under umask 0000, create_dir_all builds the missing socket-parent
    // levels as 0777 and the ancestor validation then rejects the path the
    // mount itself just created. Every level must come out 0700 instead,
    // so the mount survives the leakiest umask. The child process carries
    // the umask (`sh -c 'umask 0000 && exec ...'`) because umask is
    // process-global.
    let source = non_tmp_dir();
    let mount = non_tmp_dir();
    let socket_root = non_tmp_dir();
    let socket = socket_root.path().join("a").join("b").join("control.sock");

    let mut child = Command::new("/bin/sh")
        .arg("-c")
        .arg(format!(
            "umask 0000 && exec {} mount {} {} --security --activation-mode file \
             --control-socket {} --trusted-peer-exe {}",
            bin_path(),
            source.path().display(),
            mount.path().display(),
            socket.display(),
            test_exe(),
        ))
        .stdout(std::process::Stdio::piped())
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs under umask 0000");

    // Give the child time to reach the socket setup. Whatever it does
    // afterwards (a later gate, a successful mount that keeps running),
    // the levels it created must already be private.
    for _ in 0..50 {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) => std::thread::sleep(Duration::from_millis(100)),
            Err(e) => panic!("wait for skillfs: {e}"),
        }
    }
    if child.try_wait().ok().flatten().is_none() {
        stop_mount_child(&mut child, mount.path());
    }

    use std::os::unix::fs::PermissionsExt;
    for level in ["a", "a/b"] {
        let path = socket_root.path().join(level);
        let mode = std::fs::metadata(&path)
            .unwrap_or_else(|e| panic!("level {level} must exist: {e}"))
            .permissions()
            .mode()
            & 0o777;
        assert_eq!(
            mode, 0o700,
            "level {level} must be created 0700 under umask 0000, got {mode:o}"
        );
    }
}

#[test]
#[cfg(unix)]
fn control_socket_symlink_to_tmp_fails_before_mount() {
    // A control socket whose parent directory symlinks to a real /tmp
    // directory canonicalizes to a PrivateTmp-invisible path and must be
    // rejected, mirroring the backing-root / events-log symlink handling.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    // Real /tmp directory the symlink resolves through to.
    let tmp_target = tempfile::tempdir().expect("tmp target");
    // Symlink lives under a non-tmp parent so only canonicalization reveals
    // the /tmp destination.
    let parent = non_tmp_dir();
    let link = parent.path().join("control-link");
    std::os::unix::fs::symlink(tmp_target.path(), &link).expect("create symlink");
    let socket = link.join("control.sock");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            socket.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp rejection for symlinked control socket, got: {combined}"
    );
}

#[test]
#[cfg(unix)]
fn control_socket_ancestor_symlink_missing_parent_to_tmp_fails() {
    // The socket's direct parent (`missing-parent`) does not exist yet, and
    // an ancestor (`link`) is a symlink into /tmp. A parent-only
    // canonicalize would fall back to the raw lexical path (no /tmp prefix)
    // and wrongly pass; resolution must climb to the deepest existing
    // ancestor (`link` → /tmp) and still reject before any socket is bound.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let tmp_target = tempfile::tempdir().expect("tmp target");
    let parent = non_tmp_dir();
    let link = parent.path().join("cp-ancestor-link");
    std::os::unix::fs::symlink(tmp_target.path(), &link).expect("create symlink");
    // `missing-parent` does not exist under the symlink target.
    let socket = link.join("missing-parent").join("control.sock");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            socket.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp rejection for ancestor-symlink socket, got: {combined}"
    );
    // The socket must not have been bound under the real /tmp target.
    assert!(
        !tmp_target
            .path()
            .join("missing-parent")
            .join("control.sock")
            .exists(),
        "socket must not be bound under the /tmp symlink target on a rejected startup"
    );
}

#[test]
#[cfg(unix)]
fn dangling_symlink_to_tmp_fails_privtmp_gate() {
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let parent = non_tmp_dir();
    let missing_tmp = format!("/tmp/skillfs-dangling-privtmp-{}", std::process::id());
    assert!(!Path::new(&missing_tmp).exists());

    // Dangling leaf symlink on --ledger-backing-root.
    let backing_link = parent.path().join("backing-dangling");
    std::os::unix::fs::symlink(&missing_tmp, &backing_link).expect("create dangling backing link");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
            "--ledger-backing-root",
            backing_link.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp rejection for dangling backing root symlink, got: {combined}"
    );

    // Dangling ancestor symlink with missing trailing components on --control-socket.
    let cp_link = parent.path().join("cp-dangling");
    std::os::unix::fs::symlink(&missing_tmp, &cp_link).expect("create dangling control link");
    let socket = cp_link.join("missing-parent").join("control.sock");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            socket.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp rejection for dangling control socket symlink, got: {combined}"
    );

    // Relative dangling symlink into /tmp on --activation-events-log.
    let depth = parent.path().components().count().saturating_sub(1);
    let mut rel_target = std::path::PathBuf::new();
    for _ in 0..depth {
        rel_target.push("..");
    }
    rel_target.push(missing_tmp.trim_start_matches('/'));
    let events_link = parent.path().join("events-dangling");
    std::os::unix::fs::symlink(&rel_target, &events_link).expect("create relative dangling link");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--activation-events-log",
            events_link.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--activation-events-log")
            && combined.contains("/tmp or /var/tmp")
            && combined.contains("PrivateTmp=true"),
        "expected PrivateTmp rejection for relative dangling events log symlink, got: {combined}"
    );
}

#[test]
#[cfg(unix)]
fn daemon_facing_symlink_loop_fails_privtmp_gate() {
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let parent = non_tmp_dir();
    let link_a = parent.path().join("loop-a");
    let link_b = parent.path().join("loop-b");
    std::os::unix::fs::symlink(&link_b, &link_a).expect("create loop-a");
    std::os::unix::fs::symlink(&link_a, &link_b).expect("create loop-b");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            link_a.join("control.sock").to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket")
            && combined.contains("cannot be reliably resolved")
            && combined.contains("PrivateTmp")
            && !combined.contains("/tmp or /var/tmp")
            && !combined.contains("/run/user/$UID"),
        "expected unresolvable PrivateTmp rejection without /tmp attribution for symlink loop, got: {combined}"
    );

    // A non-directory parent under a non-tmp root must also report an
    // unresolvable path instead of claiming it resolves under /tmp.
    let regular_file = parent.path().join("not-a-dir");
    std::fs::write(&regular_file, "x").expect("create regular file");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-privtmp-test.sock",
            "--ledger-backing-root",
            regular_file.join("child").to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root")
            && combined.contains("cannot be reliably resolved")
            && combined.contains("PrivateTmp")
            && !combined.contains("/tmp or /var/tmp")
            && !combined.contains("/run/user/$UID"),
        "expected unresolvable PrivateTmp rejection without /tmp attribution for non-directory parent, got: {combined}"
    );
}

#[test]
#[cfg(unix)]
fn dangling_symlink_to_non_tmp_passes_privtmp_gate() {
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let parent = non_tmp_dir();
    let missing_non_tmp = parent.path().join("non-tmp-missing-target");
    assert!(!missing_non_tmp.exists());
    let link = parent.path().join("non-tmp-dangling");
    std::os::unix::fs::symlink(&missing_non_tmp, &link).expect("create non-tmp dangling symlink");

    // Supply --trusted-peer-exe so startup actually evaluates the PrivateTmp
    // gate and proceeds past it to control-socket enablement.
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            link.join("control.sock").to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        !combined.contains("PrivateTmp=true") && !combined.contains("/tmp or /var/tmp"),
        "non-tmp dangling symlink must pass PrivateTmp gate, got: {combined}"
    );
    assert!(
        combined.contains("control socket enabled"),
        "expected startup to pass PrivateTmp gate and enable control socket, got: {combined}"
    );
}

#[test]
fn control_plane_cli_socket_with_config_trusted_peer_passes_gate() {
    // Mixed configuration: --control-socket on the CLI, trusted peer from
    // the config file. Both are daemon-visible (non-tmp), so the control
    // plane comes up and answers an authenticated pong.
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up the control socket");
        return;
    }
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    // Only the trusted peer comes from config; the socket path is CLI-only.
    std::fs::write(
        &config_path,
        format!(
            r#"
[activation]
mode = "file"

[control_socket]
trusted_peer_exe = "{}"
"#,
            test_exe()
        ),
    )
    .unwrap();

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
            "--control-socket",
            sock_path.to_str().unwrap(),
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    let child_alive = matches!(child.try_wait(), Ok(None));
    let socket_exists = sock_path.exists();
    let probe = if socket_exists {
        probe_control_socket(&sock_path)
    } else {
        None
    };
    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output();

    assert!(
        child_alive,
        "child exited before binding the mixed CLI-socket/config-peer control socket: {:?}",
        output.map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
    );
    assert!(
        socket_exists,
        "FUSE is available but the mixed-config control socket {} was not created",
        sock_path.display()
    );
    let resp = probe.expect("mixed-config control socket must respond");
    assert!(
        response_is_authenticated_pong(&resp),
        "mixed-config control socket did not return an authenticated pong: {resp}"
    );
}

#[test]
fn control_plane_config_socket_with_cli_trusted_peer_passes_gate() {
    // Reverse mixed configuration: socket path from the config file, trusted
    // peer from the CLI. The config loader must NOT reject the path-only
    // config, and the post-merge gate must accept the CLI-supplied peer, so
    // the control plane comes up and answers an authenticated pong.
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up the control socket");
        return;
    }
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    // Only the socket path comes from config; the trusted peer is CLI-only.
    std::fs::write(
        &config_path,
        format!(
            r#"
[activation]
mode = "file"

[control_socket]
path = "{}"
"#,
            sock_path.display()
        ),
    )
    .unwrap();

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    let child_alive = matches!(child.try_wait(), Ok(None));
    let socket_exists = sock_path.exists();
    let probe = if socket_exists {
        probe_control_socket(&sock_path)
    } else {
        None
    };
    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output();

    assert!(
        child_alive,
        "child exited before binding the config-socket/CLI-peer control socket: {:?}",
        output.map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
    );
    assert!(
        socket_exists,
        "FUSE is available but the config-socket/CLI-peer control socket {} was not created",
        sock_path.display()
    );
    let resp = probe.expect("config-socket/CLI-peer control socket must respond");
    assert!(
        response_is_authenticated_pong(&resp),
        "config-socket/CLI-peer control socket did not return an authenticated pong: {resp}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// PID file cleanup tests
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn pid_file_not_left_behind_on_startup_failure() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let pid_dir = tempfile::tempdir().expect("pid dir");
    let pid_path = pid_dir.path().join("skillfs.pid");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--pid-file",
            pid_path.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success());
    assert!(
        !pid_path.exists(),
        "pid file must not be left behind after startup failure"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// Trusted writer exe startup gates
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn trusted_writer_exe_nonexistent_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--trusted-writer-exe",
            "/nonexistent/binary/path",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--trusted-writer-exe"),
        "expected trusted-writer-exe error, got: {combined}"
    );
}

#[test]
fn trusted_writer_exe_directory_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let dir = tempfile::tempdir().expect("directory for test");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--trusted-writer-exe",
            dir.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("not a regular file"),
        "expected not-a-regular-file error, got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// I2: Installer staging startup gates
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn staging_patterns_without_notify_source_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(
        &config_path,
        r#"
[activation]
mode = "file"

[install]
staging_patterns = [".openclaw-install-stage-*"]
"#,
    )
    .unwrap();

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains(
            "install.staging_patterns requires --notify-socket or --activation-events-log"
        ),
        "expected staging-requires-notify error, got: {combined}"
    );
}

#[test]
fn staging_patterns_with_activation_events_log_passes_gate() {
    // Source and events log must be non-tmp: with the PrivateTmp gate a
    // /tmp events log or source would abort startup, making the "staging
    // gate did not fire" assertion pass for the wrong reason.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    let events_dir = non_tmp_dir();
    let events_log = events_dir.path().join("events.jsonl");
    std::fs::write(
        &config_path,
        r#"
[activation]
mode = "file"

[install]
staging_patterns = [".openclaw-install-stage-*"]
"#,
    )
    .unwrap();

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
            "--activation-events-log",
            events_log.to_str().unwrap(),
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    stop_mount_child(&mut child, mount.path());
    let out = child.wait_with_output().expect("wait for child");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        !combined.contains("install.staging_patterns requires"),
        "staging gate must not fire when --activation-events-log is set, got: {combined}"
    );
    assert!(
        !combined.contains("PrivateTmp=true"),
        "PrivateTmp gate must not fire for a non-tmp source + events log, got: {combined}"
    );
}

#[test]
fn staging_patterns_with_notify_socket_passes_gate() {
    // Source and notify socket must be non-tmp for the same reason as
    // above: otherwise the PrivateTmp gate would mask the staging check.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(
        &config_path,
        r#"
[activation]
mode = "file"

[install]
staging_patterns = [".openclaw-install-stage-*"]
"#,
    )
    .unwrap();

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
            "--notify-socket",
            "/run/skillfs-staging-test.sock",
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    stop_mount_child(&mut child, mount.path());
    let out = child.wait_with_output().expect("wait for child");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        !combined.contains("install.staging_patterns requires"),
        "staging gate must not fire when --notify-socket is set, got: {combined}"
    );
    assert!(
        !combined.contains("PrivateTmp=true"),
        "PrivateTmp gate must not fire for a non-tmp source + notify socket, got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// Trusted peer control socket startup gates
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn control_socket_without_trusted_peer_exe_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--control-socket",
            "/tmp/test-skillfs.sock",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket") && combined.contains("requires a trusted peer"),
        "expected requires-trusted-peer error, got: {combined}"
    );
}

#[test]
fn trusted_peer_auth_modes_are_mutually_exclusive() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--control-socket",
            "/run/skillfs-test.sock",
            "--trusted-peer-exe",
            "/usr/bin/env",
            "--trusted-peer-key-file",
            "/run/skillfs-test.key",
        ])
        .output()
        .expect("invoke skillfs");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(!out.status.success());
    assert!(combined.contains("mutually exclusive"), "got: {combined}");
}

#[test]
fn trusted_peer_key_requires_explicit_socket() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--trusted-peer-key-file",
            "/run/skillfs-test.key",
        ])
        .output()
        .expect("invoke skillfs");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(!out.status.success());
    assert!(
        combined.contains("requires an explicit --control-socket"),
        "got: {combined}"
    );
}

#[test]
fn trusted_peer_key_with_insecure_permissions_fails_startup() {
    use std::os::unix::fs::PermissionsExt;

    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let socket_dir = non_tmp_socket_dir();
    let socket_path = socket_dir.path().join("control.sock");
    let key_dir = non_tmp_dir();
    let key_path = key_dir.path().join("peer.key");
    std::fs::write(&key_path, [3_u8; 32]).expect("write key");
    std::fs::set_permissions(&key_path, std::fs::Permissions::from_mode(0o644)).expect("chmod key");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            socket_path.to_str().unwrap(),
            "--trusted-peer-key-file",
            key_path.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(!out.status.success());
    assert!(
        combined.contains("must not grant group or other permissions"),
        "got: {combined}"
    );
    assert!(!socket_path.exists(), "socket must not bind with bad key");
}

#[test]
fn container_hmac_control_rejects_plain_notify_channel() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            "/run/skillfs-test-control.sock",
            "--trusted-peer-key-file",
            "/run/skillfs-test.key",
            "--notify-socket",
            "/run/skillfs-test-notify.sock",
        ])
        .output()
        .expect("invoke skillfs");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(!out.status.success());
    assert!(
        combined.contains("requires --notify-auth-key-file"),
        "got: {combined}"
    );
}

#[test]
fn trusted_peer_exe_without_security_fails_startup() {
    // A trusted peer with no explicit --control-socket enables the control
    // plane on the default per-user endpoint, so it is no longer rejected
    // for "requires --control-socket". It still requires --security like
    // any control-plane configuration.
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--trusted-peer-exe",
            "/usr/bin/env",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("requires --security"),
        "expected requires-security error, got: {combined}"
    );
    assert!(
        !combined.contains("requires --control-socket"),
        "trusted-peer-exe alone must no longer require --control-socket: {combined}"
    );
}

#[test]
fn control_socket_trusted_peer_exe_nonexistent_fails() {
    // Daemon-visible source and socket so the trusted-peer-exe validation
    // is the gate that fires — not the PrivateTmp gate on a /tmp fixture.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            sock_path.to_str().unwrap(),
            "--trusted-peer-exe",
            "/nonexistent/binary/path",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--trusted-peer-exe"),
        "expected trusted-peer-exe error, got: {combined}"
    );
}

#[test]
fn control_socket_trusted_peer_exe_directory_fails() {
    // Daemon-visible source and socket so the trusted-peer-exe validation
    // is the gate that fires — not the PrivateTmp gate on a /tmp fixture.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let dir = tempfile::tempdir().expect("directory for test");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            sock_path.to_str().unwrap(),
            "--trusted-peer-exe",
            dir.path().to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("not a regular file"),
        "expected not-a-regular-file error, got: {combined}"
    );
}

#[test]
fn control_socket_without_security_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--control-socket",
            "/tmp/test-skillfs.sock",
            "--trusted-peer-exe",
            bin_path(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket requires --security"),
        "expected requires-security error, got: {combined}"
    );
}

#[test]
fn control_socket_without_activation_mode_file_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--control-socket",
            "/tmp/test-skillfs.sock",
            "--trusted-peer-exe",
            bin_path(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--control-socket requires --activation-mode file"),
        "expected requires-activation-mode-file error, got: {combined}"
    );
}

#[test]
fn control_socket_with_decision_command_fails_startup() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--decision-command",
            "agent-sec-cli skill-ledger",
            "--control-socket",
            "/tmp/test-skillfs.sock",
            "--trusted-peer-exe",
            bin_path(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("mutually exclusive"),
        "expected mutually-exclusive error, got: {combined}"
    );
}

// ─────────────────────────────────────────────────────────────────────────────
// Managed mount / stop startup gates
// ─────────────────────────────────────────────────────────────────────────────

#[test]
fn managed_mount_serves_a_dot_prefixed_mountpoint() {
    // Every test harness's tempdir is dot-prefixed (`tempfile` uses a
    // `.tmp*` prefix), and the derived instance id used to sanitize the
    // leading dot into a leading dash — which the supervisor's `--instance`
    // argument rejects as an option-looking value. The supervisor then
    // died before writing its pid file, so the client's liveness check
    // never fired either: it polled the full readiness budget and failed
    // with "did not become ready" and an empty worker log tail, pointing
    // every investigation at the wrong layer.
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up a managed mount");
        return;
    }
    let source = empty_source();
    let mount_parent = tempfile::tempdir().expect("mount parent tempdir");
    let mount = mount_parent.path().join(".mnt");

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.to_str().unwrap(),
            "--managed",
        ])
        .output()
        .expect("invoke skillfs");

    // Stop the instance before asserting, so a failure does not leak a
    // detached supervisor and a live FUSE mount into later tests.
    let stop = Command::new(bin_path())
        .args(["stop", mount.to_str().unwrap()])
        .output()
        .expect("invoke skillfs stop");

    assert!(
        out.status.success(),
        "a dot-prefixed mountpoint must be servable, got: {}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("managed mount ready"),
        "expected the ready line, got: {combined}"
    );
    assert!(
        stop.status.success(),
        "stop must clean up the instance, got: {}{}",
        String::from_utf8_lossy(&stop.stdout),
        String::from_utf8_lossy(&stop.stderr),
    );
}

#[test]
fn managed_mount_survives_a_slow_environment_probe() {
    // The managed worker pays the full mount startup cost before the FUSE
    // session serves: the 24-command environment probe
    // (`EnvironmentProfile::detect` spawns one `which` per whitelisted
    // command) plus store discovery and the session start. On a host with
    // slow process spawns (WSL, network home directories) that probe alone
    // costs ~10 s, so a 10 s readiness budget tore down a worker that was
    // still probing — `skillfs mount --managed` failed on hardware the
    // blocking mode serves fine. The budget must cover that regime.
    //
    // Deterministic on any host: a `which` shim prepended to the PATH
    // sleeps half a second per probe, so the worker's startup holds at
    // least 24 x 0.5 s = 12 s of wall clock regardless of machine speed —
    // comfortably past a 10 s budget, well inside a 30 s one.
    //
    // A non-dot mountpoint keeps this test about the budget alone: a
    // dot-prefixed one would fail for the instance-id reason covered by
    // `managed_mount_serves_a_dot_prefixed_mountpoint` instead.
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up a managed mount");
        return;
    }
    let source = empty_source();
    let mount_parent = tempfile::tempdir().expect("mount parent tempdir");
    let mount = mount_parent.path().join("mnt");

    // The shim answers "present" for every probe: claiming the whole
    // whitelist is harmless for an empty source (nothing compiles against
    // the profile), and skipping the delegation to the real `which` keeps
    // the per-probe cost to one shell spawn plus the sleep, so the bounds
    // hold on slow-spawn hosts (WSL) as well as fast CI runners.
    let shim_dir = tempfile::tempdir().expect("shim tempdir");
    let which = shim_dir.path().join("which");
    std::fs::write(&which, "#!/bin/sh\nsleep 0.5\nexit 0\n").expect("write which shim");
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&which, std::fs::Permissions::from_mode(0o755))
            .expect("chmod which shim");
    }

    let path = std::env::var_os("PATH").expect("PATH");
    let mut prefixed_path = std::ffi::OsString::from(shim_dir.path());
    prefixed_path.push(":");
    prefixed_path.push(&path);

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.to_str().unwrap(),
            "--managed",
        ])
        .env("PATH", &prefixed_path)
        .output()
        .expect("invoke skillfs");

    // Stop the instance before asserting, so a failure does not leak a
    // detached supervisor and a live FUSE mount into later tests.
    let stop = Command::new(bin_path())
        .args(["stop", mount.to_str().unwrap()])
        .env("PATH", &prefixed_path)
        .output()
        .expect("invoke skillfs stop");

    assert!(
        out.status.success(),
        "managed mount must survive a slow environment probe, got: {}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("managed mount ready"),
        "expected the ready line, got: {combined}"
    );
    assert!(
        stop.status.success(),
        "stop must clean up the instance, got: {}{}",
        String::from_utf8_lossy(&stop.stdout),
        String::from_utf8_lossy(&stop.stderr),
    );
}

#[test]
fn stop_terminates_a_legacy_underscore_instance() {
    // Upgrade regression (review): instance ids that never started with a
    // dash — a mount at `/mnt/_skills` used `_skills-<hash>` — were valid
    // `--instance` values and runtime file-name prefixes, so a live
    // supervisor can be sitting on those files when the binary is
    // upgraded. If the new id derivation renamed the instance, `stop`
    // would miss the incumbent's state/pid files, print "no managed
    // mount ... (already stopped)", and leave the old supervisor running
    // — free to remount after any later unmount. Seed the runtime dir
    // exactly as the previous binary wrote it and prove the new `stop`
    // resolves and terminates the incumbent. Needs no FUSE: the incumbent
    // is a stand-in process and the mountpoint stays unmounted.
    let source = empty_source();
    let parent = tempfile::tempdir().expect("parent tempdir");
    let mount = parent.path().join("_skills");
    std::fs::create_dir(&mount).expect("create mountpoint");
    let normalized = mount.canonicalize().expect("canonicalize mountpoint");

    let runtime = tempfile::tempdir().expect("runtime tempdir");
    let dir = runtime.path().join("skillfs");
    std::fs::create_dir(&dir).expect("create runtime dir");
    let legacy_id = legacy_instance_id(&normalized);
    assert!(
        legacy_id.starts_with("_skills-"),
        "the seeded id must keep its underscore prefix, got: {legacy_id}"
    );

    // A stand-in "old supervisor": alive, holding the legacy pid file and
    // state record exactly as the previous binary would have left them.
    // The seeded `worker_program` must name the stand-in's real executable:
    // stop verifies the recorded program against /proc/<pid>/exe before
    // signaling, so a record naming a binary the stand-in is not would make
    // stop spare it as a recycled pid. The identity gate itself is covered
    // by the managed.rs unit tests; this test pins legacy-id resolution.
    let mut incumbent = Command::new("sleep")
        .arg("300")
        .spawn()
        .expect("spawn stand-in supervisor");
    let incumbent_pid_num = incumbent.id();
    std::fs::write(
        dir.join(format!("{legacy_id}.supervisor.pid")),
        format!("{}\n", incumbent.id()),
    )
    .expect("seed supervisor pid");
    let source_norm = source.path().canonicalize().expect("canonicalize source");
    let state = format!(
        "{{\"schema_version\":1,\"instance_id\":\"{legacy_id}\",\
         \"mountpoint\":\"{mp}\",\"source\":\"{src}\",\
         \"worker_program\":\"/usr/bin/sleep\",\"worker_args\":[],\
         \"desired_state\":\"mounted\"}}",
        mp = normalized.display(),
        src = source_norm.display(),
    );
    std::fs::write(dir.join(format!("{legacy_id}.state.json")), state).expect("seed managed state");

    // Reap the stand-in the moment it exits (a helper thread): a zombie
    // still answers kill(pid, 0), so the CLI's liveness wait would
    // otherwise sit out its full stop timeout on an already-dead process.
    let incumbent_exited = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let reaped = std::sync::Arc::clone(&incumbent_exited);
    std::thread::spawn(move || {
        for _ in 0..1200 {
            match incumbent.try_wait() {
                Ok(Some(_)) => {
                    reaped.store(true, std::sync::atomic::Ordering::SeqCst);
                    return;
                }
                Ok(None) => {}
                Err(_) => return,
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    });

    let out = Command::new(bin_path())
        .args(["stop", mount.to_str().unwrap()])
        .env("XDG_RUNTIME_DIR", runtime.path())
        .output()
        .expect("invoke skillfs stop");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );

    // Give the reaper a bounded window to observe the exit the CLI's stop
    // signals caused, and capture that observation BEFORE any leak cleanup.
    // The fallback below exists only so a failing run does not leak the
    // stand-in; if it could run before the capture it would satisfy the
    // very contract under test — a stop that reports success while the
    // incumbent survives (reproduced by LD_PRELOADing a kill() shim that
    // suppresses the CLI's SIGTERM/SIGKILL).
    for _ in 0..100 {
        if incumbent_exited.load(std::sync::atomic::Ordering::SeqCst) {
            break;
        }
        std::thread::sleep(Duration::from_millis(50));
    }
    let stop_terminated_incumbent = incumbent_exited.load(std::sync::atomic::Ordering::SeqCst);

    // Leak cleanup only, strictly after the observation is captured: if
    // the CLI's stop missed the stand-in, terminate it directly so a
    // failing run leaks nothing; the reaper observes the exit.
    if !stop_terminated_incumbent {
        let _ = Command::new("sh")
            .arg("-c")
            .arg(format!("kill -TERM {incumbent_pid_num}"))
            .output();
        for _ in 0..100 {
            if incumbent_exited.load(std::sync::atomic::Ordering::SeqCst) {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    assert!(out.status.success(), "stop must succeed, got: {combined}");
    assert!(
        combined.contains("stopped managed mount"),
        "stop must resolve the legacy state/pid files, got: {combined}"
    );
    assert!(
        stop_terminated_incumbent,
        "stop must terminate the incumbent supervisor, not just report success"
    );
    assert!(
        !dir.join(format!("{legacy_id}.state.json")).exists(),
        "stop must remove the legacy state file"
    );
    assert!(
        !dir.join(format!("{legacy_id}.supervisor.pid")).exists(),
        "stop must remove the legacy supervisor pid file"
    );
}

#[test]
fn managed_positional_mount_reuses_the_frozen_security_policy() {
    if !fuse_available() {
        return;
    }
    let source = empty_source();
    let tmp = tempfile::tempdir().unwrap();
    let mount = tmp.path().join("mount");
    let policy = tmp.path().join("security.toml");
    let runtime = tmp.path().join("runtime");
    let request = |extra: &[&str]| {
        Command::new(bin_path())
            .arg("mount")
            .arg(source.path())
            .arg(&mount)
            .args(["--managed", "--config"])
            .arg(&policy)
            .args(extra)
            .env("XDG_RUNTIME_DIR", &runtime)
            .output()
            .unwrap()
    };
    let settings = format!(
        "[transforms.directive]\nenabled = false\n[audit]\nlog_path = {:?}\nqueue_capacity = 8\n",
        tmp.path().join("audit.jsonl")
    );
    std::fs::write(&policy, &settings).unwrap();
    let first = request(&[]);
    std::fs::write(&policy, format!("# same policy\n{settings}")).unwrap();
    let same = request(&[
        "--skill-layout",
        "auto",
        "--activation-mode",
        "off",
        "--activation-reload-mode",
        "off",
        "--audit-queue-capacity",
        "008",
    ]);
    let different_mode = request(&["--read-only"]);
    std::fs::write(&policy, "[transforms.directive]\nenabled = true\n").unwrap();
    let changed = request(&[]);
    let snapshot = runtime
        .join("skillfs")
        .join(format!("{}.mount.toml", legacy_instance_id(&mount)));
    let frozen = std::fs::read_to_string(&snapshot);
    let stop = Command::new(bin_path())
        .arg("stop")
        .arg(&mount)
        .env("XDG_RUNTIME_DIR", runtime)
        .output()
        .unwrap();
    for o in [first, same, stop] {
        assert!(o.status.success(), "{}", String::from_utf8_lossy(&o.stderr));
    }
    assert!(!different_mode.status.success());
    assert!(!changed.status.success());
    assert_eq!(frozen.unwrap(), settings);
    assert!(!snapshot.exists());
}

#[test]
fn managed_mount_reuses_a_legacy_underscore_instance() {
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up a managed mount");
        return;
    }
    // Upgrade regression (review), live half: a real supervisor serving
    // under the legacy `_skills-<hash>` id must stay the single owner of
    // its mountpoint. The id derivation must keep the underscore prefix,
    // so a repeated managed request resolves the incumbent's pid/state
    // files ("already active") instead of unmounting it and racing a
    // competing supervisor, and `stop` must tear the incumbent down.
    let source = empty_source();
    let parent = tempfile::tempdir().expect("mount parent tempdir");
    let mount = parent.path().join("_skills");
    let runtime = tempfile::tempdir().expect("runtime tempdir");

    let first = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.to_str().unwrap(),
            "--managed",
        ])
        .env("XDG_RUNTIME_DIR", runtime.path())
        .output()
        .expect("invoke skillfs");

    let normalized = mount.canonicalize().expect("canonicalize mountpoint");
    let legacy_id = legacy_instance_id(&normalized);
    let supervisor_pid = runtime
        .path()
        .join(format!("skillfs/{legacy_id}.supervisor.pid"));

    let second = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.to_str().unwrap(),
            "--managed",
        ])
        .env("XDG_RUNTIME_DIR", runtime.path())
        .output()
        .expect("invoke skillfs again");

    // Capture the incumbent's pid file before stop removes it.
    let incumbent_pid = std::fs::read_to_string(&supervisor_pid).ok();

    // Stop before asserting, so a failure does not leak a detached
    // supervisor and a live FUSE mount into later tests.
    let stop = Command::new(bin_path())
        .args(["stop", mount.to_str().unwrap()])
        .env("XDG_RUNTIME_DIR", runtime.path())
        .output()
        .expect("invoke skillfs stop");

    // RED-shape leak guard: if `stop` missed the legacy instance (the
    // regression this test pins), tear the incumbent down directly.
    if let Some(raw) = incumbent_pid.as_deref() {
        if let Ok(pid) = raw.trim().parse::<i32>() {
            let _ = Command::new("sh")
                .arg("-c")
                .arg(format!("kill -TERM {pid}"))
                .output();
            for _ in 0..100 {
                if !is_mounted(&mount) {
                    break;
                }
                std::thread::sleep(Duration::from_millis(50));
            }
        }
    }
    force_unmount(&mount);

    let first_out = format!(
        "{}{}",
        String::from_utf8_lossy(&first.stdout),
        String::from_utf8_lossy(&first.stderr),
    );
    let second_out = format!(
        "{}{}",
        String::from_utf8_lossy(&second.stdout),
        String::from_utf8_lossy(&second.stderr),
    );
    let stop_out = format!(
        "{}{}",
        String::from_utf8_lossy(&stop.stdout),
        String::from_utf8_lossy(&stop.stderr),
    );

    assert!(
        first.status.success(),
        "an underscore-prefixed mountpoint must be servable, got: {first_out}"
    );
    assert!(
        first_out.contains("managed mount ready"),
        "expected the ready line, got: {first_out}"
    );
    assert!(
        incumbent_pid.is_some(),
        "the instance must keep its legacy underscore-prefixed id \
         ({legacy_id}.supervisor.pid), runtime files: {}",
        list_runtime_files(&runtime.path().join("skillfs")),
    );
    assert!(
        second.status.success(),
        "a repeated managed request must succeed, got: {second_out}"
    );
    assert!(
        second_out.contains("already active"),
        "a repeated managed request must reuse the incumbent supervisor \
         instead of racing a competing one, got: {second_out}"
    );
    assert!(
        stop.status.success(),
        "stop must clean up the instance, got: {stop_out}"
    );
    assert!(
        stop_out.contains("stopped managed mount"),
        "stop must resolve the legacy state/pid files, got: {stop_out}"
    );
    assert!(
        !supervisor_pid.exists(),
        "stop must remove the legacy supervisor pid file"
    );
}

#[test]
fn managed_stop_and_orphan_cleanup_spare_same_named_processes() {
    use std::os::unix::fs::MetadataExt;
    use std::path::PathBuf;
    use std::time::Instant;

    fn bounded(command: &mut Command) -> (std::process::ExitStatus, String) {
        let log = tempfile::NamedTempFile::new().expect("command log");
        let mut child = command
            .stdout(log.reopen().expect("stdout log"))
            .stderr(log.reopen().expect("stderr log"))
            .spawn()
            .expect("spawn lifecycle command");
        let deadline = Instant::now() + Duration::from_secs(40);
        loop {
            if let Some(status) = child.try_wait().expect("command status") {
                return (
                    status,
                    std::fs::read_to_string(log.path()).expect("read log"),
                );
            }
            if Instant::now() >= deadline {
                let _ = child.kill();
                let _ = child.wait();
                panic!("managed lifecycle command timed out");
            }
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    struct Cleanup {
        mount: PathBuf,
        runtime: PathBuf,
        victim: Child,
    }
    impl Drop for Cleanup {
        fn drop(&mut self) {
            let _ = bounded(
                Command::new(bin_path())
                    .arg("stop")
                    .arg(&self.mount)
                    .env("XDG_RUNTIME_DIR", &self.runtime),
            );
            force_unmount(&self.mount);
            let _ = self.victim.kill();
            let _ = self.victim.wait();
        }
    }

    for legacy in [false, true] {
        for operation in ["stop-worker", "stop-supervisor", "orphan"] {
            if operation == "orphan" && !fuse_available() {
                eprintln!("SKIP: FUSE unavailable; cannot test orphan replacement");
                continue;
            }
            let temp = tempfile::tempdir().expect("same-name process fixture");
            let mount = temp.path().join("mount");
            let source = temp.path().join("source");
            let runtime = temp.path().join("runtime");
            let state_dir = runtime.join("skillfs");
            std::fs::create_dir(&mount).expect("mountpoint");
            std::fs::create_dir(&source).expect("source");
            std::fs::create_dir_all(&state_dir).expect("runtime");
            let executable = temp.path().join("skillfs");
            std::fs::copy("/usr/bin/sleep", &executable).expect("copy same-named executable");
            let deadline = Instant::now() + Duration::from_secs(2);
            let victim = loop {
                match Command::new(&executable).arg("300").spawn() {
                    Ok(child) => break child,
                    // Parallel forks can briefly inherit the copy's writable fd.
                    Err(error)
                        if error.raw_os_error() == Some(libc::ETXTBSY)
                            && Instant::now() < deadline =>
                    {
                        std::thread::sleep(Duration::from_millis(10));
                    }
                    Err(error) => panic!("spawn victim: {error}"),
                }
            };
            let mut cleanup = Cleanup {
                mount,
                runtime,
                victim,
            };
            let pid = cleanup.victim.id();
            let recorded = std::fs::metadata(bin_path()).expect("recorded executable metadata");
            let deadline = Instant::now() + Duration::from_secs(2);
            loop {
                let exe = std::fs::read_link(format!("/proc/{pid}/exe")).expect("victim exe");
                if exe == executable {
                    break;
                }
                assert!(
                    Instant::now() < deadline,
                    "victim must finish exec before testing"
                );
                std::thread::sleep(Duration::from_millis(10));
            }
            let actual = std::fs::metadata(format!("/proc/{pid}/exe")).expect("victim identity");
            assert_ne!(
                (recorded.dev(), recorded.ino()),
                (actual.dev(), actual.ino())
            );
            let normalized = cleanup.mount.canonicalize().expect("normalized mount");
            let id = legacy_instance_id(&normalized);
            let mut state = serde_json::json!({
                "schema_version": 1,
                "instance_id": id,
                "mountpoint": normalized,
                "source": source,
                "worker_program": bin_path(),
                "worker_args": [],
                "desired_state": "mounted"
            });
            if !legacy {
                state["worker_identity"] = serde_json::json!({
                    "device": recorded.dev(), "inode": recorded.ino()
                });
            }
            let state_path = state_dir.join(format!("{id}.state.json"));
            std::fs::write(&state_path, state.to_string()).expect("seed retained state");
            let role = if operation == "stop-supervisor" {
                "supervisor"
            } else {
                "worker"
            };
            std::fs::write(state_dir.join(format!("{id}.{role}.pid")), pid.to_string())
                .expect("seed recycled pid");
            assert!(
                state_path.exists(),
                "identity checking requires retained state"
            );

            let mut command = Command::new(bin_path());
            command.env("XDG_RUNTIME_DIR", &cleanup.runtime);
            if operation == "orphan" {
                command
                    .args(["mount", "--managed"])
                    .arg(&source)
                    .arg(&cleanup.mount);
            } else {
                command.arg("stop").arg(&cleanup.mount);
            }
            let (status, output) = bounded(&mut command);
            assert!(status.success(), "legacy={legacy} {operation}: {output}");
            assert!(
                cleanup.victim.try_wait().expect("victim status").is_none(),
                "legacy={legacy} {operation} must preserve a same-named unrelated process"
            );
            if operation == "orphan" {
                assert!(output.contains("managed mount ready"), "{output}");
                assert!(is_mounted(&cleanup.mount));
                let replacement: serde_json::Value = serde_json::from_str(
                    &std::fs::read_to_string(&state_path).expect("replacement state"),
                )
                .expect("parse replacement state");
                assert_eq!(replacement["worker_identity"]["device"], recorded.dev());
                assert_eq!(replacement["worker_identity"]["inode"], recorded.ino());
            } else {
                assert!(!state_path.exists(), "stop must clean stale state");
            }
        }
    }
}

#[test]
fn managed_mount_parses_and_rejects_missing_source() {
    // `--managed` must parse, and the managed client must fail fast with a
    // clear source error before detaching a supervisor — proving the flag is
    // wired without needing FUSE.
    let parent = tempfile::tempdir().expect("parent tempdir");
    let missing_source = parent.path().join("does-not-exist");
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            missing_source.to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--managed",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("Source directory does not exist"),
        "expected missing-source error, got: {combined}"
    );
}

#[test]
fn stop_is_idempotent_when_nothing_mounted() {
    // `stop` on a path with no managed instance and nothing mounted must
    // succeed, including removal of a frozen config left before state save.
    let parent = tempfile::tempdir().expect("mount parent");
    let mount = parent.path().join("mount");
    std::fs::create_dir(&mount).expect("create mountpoint");
    let normalized = mount.canonicalize().expect("canonical mountpoint");
    let runtime = tempfile::tempdir().expect("runtime tempdir");
    let dir = runtime.path().join("skillfs");
    std::fs::create_dir(&dir).expect("create runtime directory");
    let instance_id = legacy_instance_id(&normalized);
    let frozen = dir.join(format!("{instance_id}.mount.toml"));
    std::fs::write(&frozen, "orphaned frozen config").expect("write orphaned config");
    let original = parent.path().join("original.toml");
    std::fs::write(&original, "user config unchanged").expect("write original config");
    let out = Command::new(bin_path())
        .arg("stop")
        .arg(&mount)
        .env("XDG_RUNTIME_DIR", runtime.path())
        .output()
        .expect("invoke skillfs");
    assert!(
        out.status.success(),
        "expected success (idempotent stop), stdout={} stderr={}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("no managed mount") || combined.contains("already stopped"),
        "expected idempotent no-op message, got: {combined}"
    );
    assert!(
        !frozen.exists(),
        "stop must remove the orphaned frozen config"
    );
    assert!(!dir.join(format!("{instance_id}.state.json")).exists());
    assert_eq!(
        std::fs::read_to_string(&original).expect("read original config"),
        "user config unchanged"
    );
}

#[test]
fn supervise_missing_instance_fails() {
    // The hidden supervise subcommand must fail cleanly when the instance
    // state file is absent, rather than spinning.
    let out = Command::new(bin_path())
        .args(["supervise", "--instance", "nonexistent-0000000000000000"])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("failed to load managed state"),
        "expected managed-state load error, got: {combined}"
    );
}

// Intercept only teardown in the child. Delegate mount setup to the system
// helper and simulate a host where only the final lazy detach is permitted.
fn unmount_shims(command: &mut Command, dir: &Path, deny_all: bool) {
    use std::os::unix::fs::PermissionsExt;
    for name in ["fusermount3", "umount"] {
        let helper = dir.join(name);
        std::fs::write(
            &helper,
            r#"#!/bin/sh
export PATH="$REAL_PATH"
case "$1" in
    -u|-l) echo "${0##*/} $*" >> "$CALLS" ;;
    *) exec fusermount3 "$@" ;;
esac
if [ "$1" = -l ] && [ "$DENY_ALL" = false ]; then
    exec fusermount3 -u -z "$2"
fi
exit 1
"#,
        )
        .unwrap();
        std::fs::set_permissions(helper, std::fs::Permissions::from_mode(0o755)).unwrap();
    }
    let path = std::env::var_os("PATH").unwrap();
    let mut prefixed = dir.as_os_str().to_owned();
    prefixed.push(":");
    prefixed.push(&path);
    command
        .env("PATH", prefixed)
        .env("REAL_PATH", path)
        .env("CALLS", dir.join("calls"))
        .env("DENY_ALL", deny_all.to_string());
}

#[test]
fn foreground_unmount_failure_cleans_runtime_files_and_allows_remount() {
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable");
        return;
    }
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().unwrap();
    let root = non_tmp_socket_dir();
    let socket = root.path().join("control.sock");
    let lock = root.path().join("control.sock.lock");
    let pid = root.path().join("worker.pid");
    let path = mount.path().to_str().unwrap();
    let expected = format!("fusermount3 -u {path}\nfusermount3 -u -z {path}\numount -l {path}\n");
    let mut cmd = Command::new(bin_path());
    cmd.args(["mount", "--foreground"])
        .arg(source.path())
        .arg(mount.path())
        .args([
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
        ])
        .arg(&socket)
        .arg("--trusted-peer-exe")
        .arg(test_exe())
        .arg("--pid-file")
        .arg(&pid)
        .arg("--audit-log")
        .arg(root.path().join("audit.jsonl"))
        .stdout(std::process::Stdio::null());
    let shims = tempfile::tempdir().unwrap();
    unmount_shims(&mut cmd, shims.path(), true);
    let mut first = RunningMount(cmd.spawn().unwrap(), mount.path().to_owned());
    assert!(first.wait_until_mounted());
    assert!(socket.exists() && lock.exists() && pid.exists());
    assert_eq!(first.terminate().code(), Some(1));
    assert_eq!(
        std::fs::read_to_string(shims.path().join("calls")).unwrap(),
        expected
    );
    assert!(!socket.exists() && !lock.exists() && !pid.exists());
    assert!(is_mounted(mount.path()), "expected a disconnected mount");

    // The old entry already appears in /proc/mounts. Wait for the new
    // worker to serve the mount before checking its signal path.
    let retry = tempfile::tempdir().unwrap();
    unmount_shims(&mut cmd, retry.path(), false);
    let mut second = RunningMount(cmd.spawn().unwrap(), mount.path().to_owned());
    let deadline = std::time::Instant::now() + Duration::from_secs(15);
    while !socket.exists() || std::fs::read_dir(mount.path().join("skills")).is_err() {
        assert!(second.0.try_wait().unwrap().is_none(), "remount failed");
        assert!(std::time::Instant::now() < deadline, "remount timed out");
        std::thread::sleep(Duration::from_millis(50));
    }
    let calls = retry.path().join("calls");
    assert_eq!(std::fs::read_to_string(&calls).unwrap(), expected);
    assert!(second.terminate().success());
    assert_eq!(std::fs::read_to_string(calls).unwrap(), expected.repeat(2));
    assert!(!is_mounted(mount.path()));
    assert!(!socket.exists() && !lock.exists() && !pid.exists());
}

#[test]
fn control_socket_created_and_accepts_ping() {
    // FUSE is required to bring up the mount and the control socket. Gate
    // explicitly rather than silently passing when the socket never binds.
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up the control socket");
        return;
    }
    // Daemon-visible source and socket: with the control plane enabled the
    // PrivateTmp gate rejects a daemon-facing source/socket under /tmp.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");

    // Trusted peer = this test binary, so our own probe authenticates and
    // must receive a real pong (not a permission_denied).
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            sock_path.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));

    // Capture state before teardown so the failure path never leaks the
    // mount (all assertions run after stop_mount_child).
    let child_alive = matches!(child.try_wait(), Ok(None));
    let socket_exists = sock_path.exists();
    let probe = if socket_exists {
        probe_control_socket(&sock_path)
    } else {
        None
    };

    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output();

    assert!(
        child_alive,
        "child exited before binding the control socket: {:?}",
        output.map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
    );
    assert!(
        socket_exists,
        "FUSE is available but the control socket {} was not created",
        sock_path.display()
    );
    let resp = probe.expect("control socket must respond");
    assert!(
        response_is_authenticated_pong(&resp),
        "control socket did not return an authenticated pong: {resp}"
    );
}

#[test]
fn control_socket_preserves_symlink_source_identity() {
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot test symlink source identity");
        return;
    }

    let physical_source = non_tmp_dir();
    let skill_dir = physical_source.path().join("my-skill");
    std::fs::create_dir_all(&skill_dir).unwrap();
    std::fs::write(
        skill_dir.join("SKILL.md"),
        "---\nname: my-skill\ndescription: fixture\n---\n",
    )
    .unwrap();
    let identity_parent = non_tmp_dir();
    let identity_root = identity_parent.path().join("skills-link");
    std::os::unix::fs::symlink(physical_source.path(), &identity_root).unwrap();

    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            identity_root.to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            sock_path.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(Duration::from_secs(2));
    let child_alive = matches!(child.try_wait(), Ok(None));
    let request_identity = identity_root.join("my-skill");
    let request = serde_json::json!({
        "schemaVersion": "1",
        "method": "skill.resolveLiveSource",
        "canonicalSkillDir": request_identity,
    });
    let response = request_control_socket(&sock_path, &request.to_string());

    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output();

    assert!(
        child_alive,
        "child exited before serving symlink identity: {:?}",
        output.map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
    );
    let response: serde_json::Value =
        serde_json::from_str(&response.expect("control socket must respond")).unwrap();
    assert_eq!(response["ok"], true);
    assert_eq!(
        response["result"]["canonicalSkillDir"],
        request_identity.to_string_lossy().as_ref()
    );
    assert_eq!(response["result"]["skillId"], "my-skill");
    assert_eq!(
        response["result"]["liveSkillDir"],
        physical_source
            .path()
            .canonicalize()
            .unwrap()
            .join("my-skill")
            .to_string_lossy()
            .as_ref()
    );
}

#[test]
fn control_socket_default_endpoint_used_when_no_path() {
    // A trusted peer with no explicit --control-socket binds the default
    // per-user endpoint /run/user/<uid>/skillfs/control.sock.
    let _serial = DEFAULT_ENDPOINT_LOCK
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    let uid_out = Command::new("id").arg("-u").output().expect("id -u");
    let uid = String::from_utf8_lossy(&uid_out.stdout).trim().to_string();
    let runtime_dir = format!("/run/user/{uid}");
    if !std::path::Path::new(&runtime_dir).is_dir() {
        eprintln!("SKIP: {runtime_dir} unavailable; cannot test default endpoint");
        return;
    }
    let default_sock = format!("{runtime_dir}/skillfs/control.sock");

    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot test default endpoint end-to-end");
        return;
    }
    // Refuse to run if the default endpoint is already occupied — otherwise
    // a pre-existing listener would make this test a false positive.
    let sock_path = std::path::PathBuf::from(&default_sock);
    if sock_path.exists() {
        eprintln!("SKIP: default endpoint {default_sock} already in use");
        return;
    }

    // Daemon-visible source: with the control plane enabled and no backing
    // root, the resolver's live root falls back to the source, so a source
    // under /tmp would be rejected by the PrivateTmp gate.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    // Trusted peer = this test binary, so our own probe authenticates and
    // receives a real pong (not a permission_denied that could mask a
    // different instance answering on a pre-existing socket).
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            // No --control-socket: the default endpoint must be used.
            "--trusted-peer-exe",
            &test_exe(),
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));

    // The child must still be running: a dead child means startup failed,
    // which is a real failure now that FUSE is known available.
    let child_alive = matches!(child.try_wait(), Ok(None));
    let socket_exists = sock_path.exists();
    let uid_ok = if socket_exists {
        use std::os::unix::fs::MetadataExt;
        std::fs::metadata(&sock_path).map(|m| m.uid()).ok()
    } else {
        None
    };
    let probe = if socket_exists {
        probe_control_socket(&sock_path)
    } else {
        None
    };

    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output();

    assert!(
        child_alive,
        "child exited before binding the default endpoint: {:?}",
        output.map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
    );
    assert!(
        socket_exists,
        "FUSE is available but the default endpoint {default_sock} was not created"
    );
    // Under /run/user, never a public temp directory.
    assert!(
        !default_sock.contains("/tmp") && !default_sock.contains("/var/tmp"),
        "default endpoint must not use a public temp dir"
    );
    // Owned by the current uid.
    let our_uid: u32 = uid.parse().expect("uid");
    assert_eq!(
        uid_ok,
        Some(our_uid),
        "default endpoint must be owned by us"
    );
    // An authenticated pong proves a live server that trusts this binary —
    // not some other instance that pre-occupied the path.
    let resp = probe.expect("default endpoint must respond");
    assert!(
        response_is_authenticated_pong(&resp),
        "default endpoint did not return an authenticated pong: {resp}"
    );
}

#[test]
fn control_socket_config_only_default_endpoint() {
    // Config-only trusted peer (no path, no CLI control-socket flags) must
    // enable the control plane on the default per-user endpoint — the
    // config loader no longer rejects a trusted_peer_exe without a path.
    let _serial = DEFAULT_ENDPOINT_LOCK
        .lock()
        .unwrap_or_else(|e| e.into_inner());
    let uid_out = Command::new("id").arg("-u").output().expect("id -u");
    let uid = String::from_utf8_lossy(&uid_out.stdout).trim().to_string();
    let runtime_dir = format!("/run/user/{uid}");
    if !Path::new(&runtime_dir).is_dir() {
        eprintln!("SKIP: {runtime_dir} unavailable; cannot test default endpoint");
        return;
    }
    let default_sock = format!("{runtime_dir}/skillfs/control.sock");
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot test default endpoint end-to-end");
        return;
    }
    let sock_path = std::path::PathBuf::from(&default_sock);
    if sock_path.exists() {
        eprintln!("SKIP: default endpoint {default_sock} already in use");
        return;
    }

    // Daemon-visible source (see the sibling default-endpoint test): the
    // PrivateTmp gate rejects a /tmp source-fallback when the control plane
    // is enabled.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    // Only a trusted peer, no [control_socket].path.
    std::fs::write(
        &config_path,
        format!(
            r#"
[activation]
mode = "file"

[control_socket]
trusted_peer_exe = "{}"
"#,
            test_exe()
        ),
    )
    .unwrap();

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    let child_alive = matches!(child.try_wait(), Ok(None));
    let socket_exists = sock_path.exists();
    let probe = if socket_exists {
        probe_control_socket(&sock_path)
    } else {
        None
    };

    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output();

    assert!(
        child_alive,
        "child exited before binding the config-only default endpoint: {:?}",
        output.map(|o| String::from_utf8_lossy(&o.stderr).into_owned())
    );
    assert!(
        socket_exists,
        "FUSE is available but the config-only default endpoint was not created"
    );
    let resp = probe.expect("config-only default endpoint must respond");
    assert!(
        response_is_authenticated_pong(&resp),
        "config-only default endpoint did not return an authenticated pong: {resp}"
    );
}

#[test]
fn control_socket_in_place_without_backing_root_fails_startup() {
    // An in-place mount (source == mountpoint) with the control plane
    // enabled must require --ledger-backing-root: the FUSE over-mount hides
    // the physical source, so the resolver would otherwise read the
    // current/fallback/hidden view instead of the live source. This must
    // fail startup, not silently mount.
    //
    // Daemon-visible source and socket so the PrivateTmp gate passes and the
    // in-place backing-root gate is the one that fires.
    let source = non_tmp_dir();
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            // Same path → in-place mount.
            source.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            sock_path.to_str().unwrap(),
            "--trusted-peer-exe",
            bin_path(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(
        !out.status.success(),
        "in-place control-socket mount without backing root must fail startup"
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root"),
        "error must require --ledger-backing-root, got: {combined}"
    );
    // The socket must not have been created — startup failed first.
    assert!(
        !sock_path.exists(),
        "no control socket must be bound on a rejected startup"
    );
}

#[test]
fn in_place_notify_without_resolver_fails_startup() {
    let source = non_tmp_dir();
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            source.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-in-place-notify.sock",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("authenticated live-source resolver")
            && combined.contains("--trusted-peer-exe"),
        "in-place notify must require the resolver control plane, got: {combined}"
    );
    assert!(
        !combined.contains("--ledger-backing-root setup failed"),
        "resolver gate must run before backing-root setup, got: {combined}"
    );
}

#[test]
fn in_place_notify_with_resolver_reaches_backing_root_gate() {
    let source = non_tmp_dir();
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            source.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-in-place-notify.sock",
            "--trusted-peer-exe",
            bin_path(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("--ledger-backing-root"),
        "resolver-enabled in-place notify must reach backing-root gate, got: {combined}"
    );
    assert!(
        !combined.contains("authenticated live-source resolver"),
        "configured resolver must satisfy the notify gate, got: {combined}"
    );
}

#[test]
fn out_of_place_notify_with_backing_root_without_resolver_fails_startup() {
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing = mount.path().join("backing");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-out-of-place-notify.sock",
            "--ledger-backing-root",
            backing.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("authenticated live-source resolver")
            && combined.contains("--trusted-peer-exe")
            && combined.contains("--ledger-backing-root"),
        "backing-root notify must require the resolver control plane, got: {combined}"
    );
    assert!(
        !backing.exists(),
        "resolver gate must run before backing-root setup"
    );
}

#[test]
fn config_backing_root_with_notify_without_resolver_fails_startup() {
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let backing = mount.path().join("backing");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(
        &config_path,
        format!(
            "[activation]\nmode = \"file\"\n[ledger]\nbacking_root = \"{}\"\n",
            backing.display()
        ),
    )
    .unwrap();

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
            "--notify-socket",
            "/run/skillfs-config-backing-notify.sock",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(!out.status.success(), "expected non-zero exit");
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("authenticated live-source resolver")
            && combined.contains("--ledger-backing-root"),
        "merged config backing root must require the resolver, got: {combined}"
    );
    assert!(
        !backing.exists(),
        "resolver gate must run before config backing-root setup"
    );
}

#[test]
fn out_of_place_notify_with_backing_root_and_resolver_passes_gate() {
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let combined = run_briefly(
        mount.path(),
        &[
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--activation-mode",
            "file",
            "--notify-socket",
            "/run/skillfs-out-of-place-notify.sock",
            "--ledger-backing-root",
            source.path().to_str().unwrap(),
            "--trusted-peer-exe",
            bin_path(),
        ],
    );
    assert!(
        !combined.contains("authenticated live-source resolver"),
        "configured resolver must satisfy backing-root notify gate, got: {combined}"
    );
}

// ---------------------------------------------------------------------------
// Hermes layout + security gates (H2)
// ---------------------------------------------------------------------------

#[test]
fn hermes_security_activation_file_passes_gate() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--skill-layout",
            "hermes",
            "--security",
            "--activation-mode",
            "file",
            "--foreground",
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output().expect("wait");
    assert!(
        !is_mounted(mount.path()),
        "test mount must be removed after child shutdown: {}",
        mount.path().display()
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr),
    );
    assert!(
        !combined.contains("incompatible"),
        "hermes + security + activation-mode file must pass gate: {combined}"
    );
}

#[test]
fn hermes_decision_command_rejected() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--skill-layout",
            "hermes",
            "--security",
            "--decision-command",
            "echo",
        ])
        .output()
        .expect("invoke skillfs");
    assert!(
        !out.status.success(),
        "hermes + decision-command must fail startup"
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("incompatible"),
        "error must mention incompatibility: {combined}"
    );
}

#[test]
fn hermes_control_socket_allowed() {
    // The read-only resolver derives full nested skill ids from the
    // canonical path, so Hermes layout is compatible with the control
    // socket. The blanket incompatibility gate has been removed. Prove a
    // live, authenticated server actually comes up — not merely that no
    // "incompatible" text was printed (which an unrelated startup failure
    // could mask).
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up the Hermes control socket");
        return;
    }
    // Daemon-visible source and socket so the PrivateTmp gate does not
    // reject the control plane on a /tmp fixture.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--skill-layout",
            "hermes",
            "--security",
            "--activation-mode",
            "file",
            "--control-socket",
            sock_path.to_str().unwrap(),
            "--trusted-peer-exe",
            &test_exe(),
            "--foreground",
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    // Capture all state before teardown so the failure path never leaks the
    // mount (assertions run after stop_mount_child).
    let child_alive = matches!(child.try_wait(), Ok(None));
    let socket_exists = sock_path.exists();
    let probe = if socket_exists {
        probe_control_socket(&sock_path)
    } else {
        None
    };
    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output().expect("wait");
    let still_mounted = is_mounted(mount.path());
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr),
    );

    assert!(
        !still_mounted,
        "test mount must be removed after child shutdown: {}",
        mount.path().display()
    );
    assert!(
        !combined.contains("incompatible"),
        "hermes + control-socket must not trigger an incompatibility gate: {combined}"
    );
    assert!(
        child_alive,
        "child exited before binding the Hermes control socket: {combined}"
    );
    assert!(
        socket_exists,
        "FUSE is available but the Hermes control socket was not created: {combined}"
    );
    let resp = probe.expect("hermes control socket must respond");
    assert!(
        response_is_authenticated_pong(&resp),
        "hermes control socket server did not return an authenticated pong: {resp}"
    );
}

#[test]
fn hermes_layout_without_security_passes_gate() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--skill-layout",
            "hermes",
            "--foreground",
        ])
        .stderr(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output().expect("wait");
    assert!(
        !is_mounted(mount.path()),
        "test mount must be removed after child shutdown: {}",
        mount.path().display()
    );
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        !stderr.contains("incompatible"),
        "hermes without security must not trigger incompatibility gate: {stderr}"
    );
}

#[test]
fn hermes_config_decision_command_rejected() {
    let source = empty_source();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(
        &config_path,
        r#"
[skills]
layout = "hermes"

[decision]
command = "agent-sec-cli skill-ledger"
"#,
    )
    .unwrap();

    let out = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
        ])
        .output()
        .expect("invoke skillfs");
    assert!(
        !out.status.success(),
        "hermes (config) + decision-command (config) must fail"
    );
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr),
    );
    assert!(
        combined.contains("incompatible"),
        "config-sourced hermes + decision-command must be rejected: {combined}"
    );
}

#[test]
fn hermes_config_control_socket_allowed() {
    // Config-sourced Hermes + control socket is allowed: the read-only
    // resolver derives full nested skill ids, so no incompatibility gate
    // fires. Prove a live, authenticated server comes up rather than just
    // asserting the absence of "incompatible".
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot bring up the Hermes control socket");
        return;
    }
    // Daemon-visible source and socket so the PrivateTmp gate does not
    // reject the control plane on a /tmp fixture.
    let source = non_tmp_dir();
    let mount = tempfile::tempdir().expect("mount tempdir");
    let sock_dir = non_tmp_socket_dir();
    let sock_path = sock_dir.path().join("skillfs.sock");
    let config_dir = tempfile::tempdir().expect("config dir");
    let config_path = config_dir.path().join("security.toml");
    std::fs::write(
        &config_path,
        format!(
            r#"
[skills]
layout = "hermes"

[activation]
mode = "file"

[control_socket]
path = "{}"
trusted_peer_exe = "{}"
"#,
            sock_path.display(),
            test_exe()
        ),
    )
    .unwrap();

    let mut child = Command::new(bin_path())
        .args([
            "mount",
            source.path().to_str().unwrap(),
            mount.path().to_str().unwrap(),
            "--security",
            "--config",
            config_path.to_str().unwrap(),
            "--foreground",
        ])
        .stderr(std::process::Stdio::piped())
        .stdout(std::process::Stdio::piped())
        .spawn()
        .expect("spawn skillfs");

    std::thread::sleep(std::time::Duration::from_secs(2));
    // Capture all state before teardown so the failure path never leaks the
    // mount (assertions run after stop_mount_child).
    let child_alive = matches!(child.try_wait(), Ok(None));
    let socket_exists = sock_path.exists();
    let probe = if socket_exists {
        probe_control_socket(&sock_path)
    } else {
        None
    };
    stop_mount_child(&mut child, mount.path());
    let output = child.wait_with_output().expect("wait");
    let still_mounted = is_mounted(mount.path());
    let combined = format!(
        "{}{}",
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr),
    );

    assert!(
        !still_mounted,
        "test mount must be removed after child shutdown: {}",
        mount.path().display()
    );
    assert!(
        !combined.contains("incompatible"),
        "config-sourced hermes + control-socket must not trigger an incompatibility gate: {combined}"
    );
    assert!(
        child_alive,
        "child exited before binding the config-sourced Hermes control socket: {combined}"
    );
    assert!(
        socket_exists,
        "FUSE is available but the config-sourced Hermes control socket was not created: {combined}"
    );
    let resp = probe.expect("hermes (config) control socket must respond");
    assert!(
        response_is_authenticated_pong(&resp),
        "hermes (config) control socket server did not return an authenticated pong: {resp}"
    );
}

#[test]
fn mount_file_rejects_invalid_configuration_and_option_mixing() {
    let temp = tempfile::tempdir().unwrap();
    let config = temp.path().join("mount.toml");
    let mount = temp.path().join("mount");
    let source = temp.path().join("source");
    std::fs::create_dir(&source).unwrap();
    let valid = format!("mountpoint = {:?}\nsources = [{:?}]\n", mount, source);
    let cases = [
        (
            "mountpoint = '/mnt/view'\nsources = []\n".to_string(),
            vec![],
            "must not be empty",
        ),
        (
            "mountpoint = '/mnt/view'\nsources = ['relative']\n".to_string(),
            vec![],
            "absolute",
        ),
        (
            format!("{valid}unexpected = true\n"),
            vec![],
            "unknown field",
        ),
        (valid.clone(), vec!["--security"], "cannot be combined"),
        (
            valid.clone(),
            vec!["--managed", "--security"],
            "cannot be combined",
        ),
        (
            valid.clone(),
            vec!["--skill-layout", "hermes"],
            "cannot be combined",
        ),
        (
            valid.clone(),
            vec![source.to_str().unwrap(), mount.to_str().unwrap()],
            "cannot be combined",
        ),
        ("[audit]\n".to_string(), vec![], "SOURCE is required"),
    ];
    for (body, extra, expected) in cases {
        std::fs::write(&config, body).unwrap();
        let out = Command::new(bin_path())
            .args(["mount", "--config"])
            .arg(&config)
            .args(extra)
            .output()
            .unwrap();
        assert!(!out.status.success());
        assert!(
            String::from_utf8_lossy(&out.stderr).contains(expected),
            "{}",
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(!mount.exists());
    }
}

#[test]
fn managed_mount_file_validates_all_sources_before_creating_resources() {
    let temp = tempfile::tempdir().expect("mount fixture");
    let source = temp.path().join("source");
    let missing = temp.path().join("missing-source");
    let mount = temp.path().join("mount");
    let runtime = temp.path().join("runtime");
    let config = temp.path().join("mount.toml");
    std::fs::create_dir(&source).expect("create source");
    let canary = source.join("keep.txt");
    std::fs::write(&canary, "source must stay untouched\n").expect("write source canary");
    // The second root must be checked before the managed client creates state
    // or detaches a supervisor; validating only sources[0] is insufficient.
    let body = format!(
        "mountpoint = {:?}\nsources = [{:?}, {:?}]\n",
        mount, source, missing
    );
    std::fs::write(&config, &body).expect("write mount config");

    let out = Command::new(bin_path())
        .args(["mount", "--managed", "--config"])
        .arg(&config)
        .env("XDG_RUNTIME_DIR", &runtime)
        .output()
        .expect("invoke skillfs");
    let mount_created = mount.exists();
    let runtime_created = runtime.exists();
    // Clean up before asserting if a regression unexpectedly started a mount.
    if mount_created || runtime_created {
        let _ = Command::new(bin_path())
            .arg("stop")
            .arg(&mount)
            .env("XDG_RUNTIME_DIR", &runtime)
            .output();
    }
    let stderr = String::from_utf8_lossy(&out.stderr);
    assert!(!out.status.success(), "expected source validation failure");
    assert!(
        stderr.contains("cannot resolve source")
            && stderr.contains(missing.to_str().expect("UTF-8 fixture path")),
        "expected missing second source error, got: {stderr}"
    );
    assert!(!mount_created, "validation must not create the mountpoint");
    assert!(!runtime_created, "validation must not create managed state");
    assert!(!missing.exists(), "validation must not create source roots");
    assert_eq!(
        std::fs::read_to_string(&canary).expect("read source canary"),
        "source must stay untouched\n"
    );
    assert_eq!(
        std::fs::read_to_string(&config).expect("read original config"),
        body
    );
}

#[test]
fn managed_mount_file_startup_failure_cleans_frozen_config() {
    for blocked in ["supervisor.log", "state.json"] {
        let temp = tempfile::tempdir().expect("mount fixture");
        let source = temp.path().join("source");
        let mount = temp.path().join("mount");
        let runtime = temp.path().join("runtime");
        let dir = runtime.join("skillfs");
        std::fs::create_dir(&source).expect("create source");
        std::fs::create_dir(&mount).expect("create mountpoint");
        std::fs::create_dir_all(&dir).expect("create runtime directory");
        let normalized = mount.canonicalize().expect("canonical mountpoint");
        let instance_id = legacy_instance_id(&normalized);
        let obstacle = dir.join(format!("{instance_id}.{blocked}"));
        // A directory fails log opening or state publication before any child
        // can start, independently of FUSE availability and user privileges.
        std::fs::create_dir(&obstacle).expect("create publication obstacle");
        let canary = source.join("keep.txt");
        std::fs::write(&canary, "source must stay untouched\n").expect("write source canary");
        let config = temp.path().join("original.toml");
        let body = format!("mountpoint = {:?}\nsources = [{:?}]\n", normalized, source);
        std::fs::write(&config, &body).expect("write original config");

        let out = Command::new(bin_path())
            .args(["mount", "--managed", "--config"])
            .arg(&config)
            .env("XDG_RUNTIME_DIR", &runtime)
            .output()
            .expect("invoke skillfs");
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(!out.status.success(), "{blocked} must reject startup");
        let expected = if blocked == "supervisor.log" {
            "failed to open supervisor log"
        } else {
            "Is a directory"
        };
        assert!(stderr.contains(expected), "{blocked}: {stderr}");
        assert!(obstacle.is_dir(), "the pre-existing directory must remain");
        assert!(
            !dir.join(format!("{instance_id}.mount.toml")).exists(),
            "{blocked} must clean up the frozen config"
        );
        if blocked == "supervisor.log" {
            assert!(!dir.join(format!("{instance_id}.state.json")).exists());
        }
        for suffix in ["supervisor.pid", "worker.pid"] {
            assert!(!dir.join(format!("{instance_id}.{suffix}")).exists());
        }
        assert_eq!(
            std::fs::read_to_string(&canary).expect("read source canary"),
            "source must stay untouched\n"
        );
        assert_eq!(
            std::fs::read_to_string(&config).expect("read original config"),
            body
        );
    }
}

#[test]
fn managed_worker_log_failure_returns_promptly() {
    let mut timings = Vec::new();
    for config_mode in [false, true] {
        let temp = tempfile::tempdir().expect("mount fixture");
        let source = temp.path().join("source");
        let mount = temp.path().join("mount");
        let runtime = temp.path().join("runtime");
        let dir = runtime.join("skillfs");
        std::fs::create_dir(&source).expect("create source");
        std::fs::create_dir(&mount).expect("create mountpoint");
        std::fs::create_dir_all(&dir).expect("create runtime directory");
        let normalized = mount.canonicalize().expect("canonical mountpoint");
        let instance_id = legacy_instance_id(&normalized);
        let obstacle = dir.join(format!("{instance_id}.worker.log"));
        // Fail after the detached supervisor starts but before it spawns a
        // worker, without depending on FUSE availability or privileges.
        std::fs::create_dir(&obstacle).expect("create worker log obstacle");
        let config = temp.path().join("original.toml");
        let body = format!("mountpoint = {:?}\nsources = [{:?}]\n", normalized, source);
        std::fs::write(&config, &body).expect("write original config");

        let mut command = Command::new(bin_path());
        command.args(["mount", "--managed"]);
        if config_mode {
            command.arg("--config").arg(&config);
        } else {
            command.arg(&source).arg(&mount);
        }
        let started = std::time::Instant::now();
        let out = command
            .env("XDG_RUNTIME_DIR", &runtime)
            .output()
            .expect("invoke skillfs");
        let elapsed = started.elapsed();
        eprintln!("worker log failure: config_mode={config_mode}, elapsed={elapsed:?}");
        timings.push((config_mode, elapsed));

        assert!(
            !out.status.success(),
            "worker log failure must reject startup"
        );
        let stderr = String::from_utf8_lossy(&out.stderr);
        assert!(stderr.contains("did not become ready"), "{stderr}");
        // The supervisor reports its error after removing the readiness files.
        let log_deadline = std::time::Instant::now() + Duration::from_secs(1);
        loop {
            let supervisor_log =
                std::fs::read_to_string(dir.join(format!("{instance_id}.supervisor.log")))
                    .expect("read supervisor log");
            if supervisor_log.contains("failed to open worker log") {
                break;
            }
            assert!(std::time::Instant::now() < log_deadline, "{supervisor_log}");
            std::thread::sleep(Duration::from_millis(10));
        }
        assert!(obstacle.is_dir(), "the pre-existing directory must remain");
        for suffix in ["state.json", "mount.toml", "supervisor.pid", "worker.pid"] {
            assert!(
                !dir.join(format!("{instance_id}.{suffix}")).exists(),
                "config_mode={config_mode}: startup failure must clean up {suffix}"
            );
        }
        assert_eq!(
            std::fs::read_to_string(&config).expect("read original config"),
            body
        );
    }
    for (config_mode, elapsed) in timings {
        assert!(
            elapsed < Duration::from_secs(5),
            "config_mode={config_mode}: startup failure took {elapsed:?}"
        );
    }
}

#[test]
fn managed_mount_file_recovers_from_frozen_config_and_stays_stopped() {
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable; cannot exercise managed worker recovery");
        return;
    }

    // Run FUSE reads out of process too: a broken endpoint must fail this test
    // within a deadline instead of hanging the test harness on read(2).
    fn bounded(
        command: &mut Command,
        timeout: Duration,
    ) -> std::io::Result<(std::process::ExitStatus, String)> {
        use std::os::unix::process::CommandExt;
        let log = tempfile::NamedTempFile::new()?;
        let output = log.reopen()?;
        let mut child = command
            .process_group(0)
            .stdout(output.try_clone()?)
            .stderr(output)
            .spawn()?;
        let deadline = std::time::Instant::now() + timeout;
        let result = loop {
            match child.try_wait() {
                Ok(Some(status)) => break Ok(status),
                Err(error) => break Err(error),
                Ok(None) if std::time::Instant::now() >= deadline => {
                    break Err(std::io::Error::new(
                        std::io::ErrorKind::TimedOut,
                        "managed lifecycle command timed out",
                    ));
                }
                Ok(None) => std::thread::sleep(Duration::from_millis(50)),
            }
        };
        if result.is_err() {
            // The shell's content readers share this private process group.
            unsafe { libc::kill(-(child.id() as i32), libc::SIGKILL) };
            let _ = child.wait();
        }
        let output = std::fs::read_to_string(log.path())?;
        result.map(|status| (status, output))
    }

    fn process_identity(pid: i32) -> Option<(i32, String)> {
        if pid <= 1 {
            return None;
        }
        let stat = std::fs::read_to_string(format!("/proc/{pid}/stat")).ok()?;
        let fields: Vec<_> = stat.rsplit_once(')')?.1.split_whitespace().collect();
        if fields.first() == Some(&"Z") {
            return None;
        }
        Some((pid, fields.get(19)?.to_string()))
    }

    fn recorded_process(path: &Path) -> Option<(i32, String)> {
        process_identity(std::fs::read_to_string(path).ok()?.trim().parse().ok()?)
    }

    struct ManagedMount {
        mount: std::path::PathBuf,
        redirect: std::path::PathBuf,
        runtime: std::path::PathBuf,
        processes: Vec<(i32, String)>,
    }
    impl ManagedMount {
        fn remember_processes(&mut self) {
            if let Ok(entries) = std::fs::read_dir(self.runtime.join("skillfs")) {
                for entry in entries.flatten() {
                    if entry.path().extension().is_some_and(|ext| ext == "pid") {
                        if let Some(identity) = recorded_process(&entry.path()) {
                            if !self.processes.contains(&identity) {
                                self.processes.push(identity);
                            }
                        }
                    }
                }
            }
        }
    }
    impl Drop for ManagedMount {
        fn drop(&mut self) {
            self.remember_processes();
            for mount in [&self.mount, &self.redirect] {
                let _ = bounded(
                    Command::new(bin_path())
                        .arg("stop")
                        .arg(mount)
                        .env("XDG_RUNTIME_DIR", &self.runtime),
                    Duration::from_secs(15),
                );
            }
            self.remember_processes();
            for identity in &self.processes {
                if process_identity(identity.0).as_ref() == Some(identity) {
                    // Never signal a PID reused after one of our workers exits.
                    unsafe { libc::kill(identity.0, libc::SIGKILL) };
                }
            }
            force_unmount(&self.mount);
            force_unmount(&self.redirect);
        }
    }

    fn content(mount: &Path, winner: &str, active: &str, hidden: &str) -> bool {
        let script = r#"
set -eu
test "$(cat "$1/plugins/custom/report.txt")" = "package"
test "$(cat "$1/skills/demo/resource.txt")" = "$2"
grep -Fx -- "$2" "$1/skills/demo/SKILL.md"
test ! -e "$1/skills/demo/low-only.txt"
test "$(cat "$1/skills/$3/resource.txt")" = "$3 from lower source"
ls -1 "$1/skills" | grep -Fx -- "$3"
if ls -1 "$1/skills" | grep -Fx -- "$4"; then exit 1; fi
grep -F -- "$1/skills/$4" "$1/skills/skill-discover/SKILL.md"
"#;
        match bounded(
            Command::new("sh")
                .args(["-c", script, "managed-content"])
                .arg(mount)
                .args([winner, active, hidden]),
            Duration::from_secs(5),
        ) {
            Ok((status, _)) => status.success(),
            Err(error) if error.kind() == std::io::ErrorKind::TimedOut => false,
            Err(error) => panic!("mounted content probe failed: {error}"),
        }
    }

    let temp = tempfile::tempdir().expect("managed recovery fixture");
    let root = temp.path().canonicalize().expect("canonical fixture root");
    let high = root.join("high");
    let low = root.join("low");
    let redirected_source = root.join("redirected-source");
    for (source, name, body) in [
        (&high, "demo", "winner"),
        (&low, "demo", "shadowed"),
        (&low, "other", "other from lower source"),
        (&low, "reserve", "reserve from lower source"),
        (&redirected_source, "demo", "redirected"),
    ] {
        std::fs::create_dir_all(source.join(name)).expect("create skill");
        std::fs::write(
            source.join(name).join("SKILL.md"),
            format!("---\nname: {name}\ndescription: fixture\n---\n{body}\n"),
        )
        .expect("write skill");
        std::fs::write(source.join(name).join("resource.txt"), body).expect("write resource");
    }
    std::fs::write(low.join("demo/low-only.txt"), "must not merge").unwrap();
    let views = |active: &str, hidden: &str| {
        format!(
            "[[view]]\nname = 'default'\ndefault = true\nskills = ['demo', '{active}']\n\
             [[view]]\nname = 'secondary'\nskills = ['{hidden}']\n"
        )
    };
    std::fs::write(high.join("skillfs-views.toml"), views("other", "reserve")).unwrap();
    // An alternate lower-root view must not override the primary root's views.
    std::fs::write(
        low.join("skillfs-views.toml"),
        "[[view]]\nname = 'default'\ndefault = true\nskills = []\n",
    )
    .unwrap();
    let mut instance = ManagedMount {
        mount: root.join("mount"),
        redirect: root.join("redirected-mount"),
        runtime: root.join("runtime"),
        processes: Vec::new(),
    };
    let package = root.join("reports");
    std::fs::create_dir(&package).unwrap();
    std::fs::write(package.join("plugin.json"), PLUGIN).unwrap();
    std::fs::write(package.join("report.txt"), "package").unwrap();
    let original = root.join("original.toml");
    std::fs::write(
        &original,
        format!(
            "mountpoint = {:?}\nsources = [{:?}, {:?}]\n\
             [[packages]]\nroot = {package:?}\nid = 'custom'\n",
            instance.mount, high, low
        ),
    )
    .unwrap();
    let (status, output) = bounded(
        Command::new(bin_path())
            .args(["mount", "--managed", "--config"])
            .arg(&original)
            .env("XDG_RUNTIME_DIR", &instance.runtime),
        Duration::from_secs(45),
    )
    .expect("bounded managed startup");
    assert!(status.success(), "managed startup failed: {output}");
    assert!(output.contains("managed mount ready"), "{output}");
    instance.remember_processes();
    assert!(is_mounted(&instance.mount));
    assert!(content(&instance.mount, "winner", "other", "reserve"));

    // Both roots make the worker read-only. An explicit flag is equivalent,
    // while a new log destination would require changing the running worker.
    for (extra, should_match) in [
        (vec!["--read-only".into()], true),
        (
            vec![
                "--log-file".into(),
                root.join("changed.log").into_os_string(),
            ],
            false,
        ),
    ] {
        let (status, output) = bounded(
            Command::new(bin_path())
                .args(["mount", "--managed", "--config"])
                .arg(&original)
                .args(extra)
                .current_dir(&root)
                .env("XDG_RUNTIME_DIR", &instance.runtime),
            Duration::from_secs(45),
        )
        .expect("bounded reapply");
        assert_eq!(status.success(), should_match, "{output}");
    }

    let runtime = instance.runtime.join("skillfs");
    let state_paths: Vec<_> = std::fs::read_dir(&runtime)
        .unwrap()
        .map(Result::unwrap)
        .filter(|entry| entry.file_name().to_string_lossy().ends_with(".state.json"))
        .map(|entry| entry.path())
        .collect();
    assert_eq!(state_paths.len(), 1, "one isolated managed instance");
    let state_path = &state_paths[0];
    let state_bytes = std::fs::read(state_path).unwrap();
    let state: serde_json::Value = serde_json::from_slice(&state_bytes).unwrap();
    let id = state["instance_id"].as_str().unwrap();
    let frozen = runtime.join(format!("{id}.mount.toml"));
    let worker_file = runtime.join(format!("{id}.worker.pid"));
    let supervisor_file = runtime.join(format!("{id}.supervisor.pid"));
    let frozen_bytes = std::fs::read(&frozen).unwrap();
    assert_eq!(state["mountpoint"], instance.mount.to_str().unwrap());
    assert_eq!(state["desired_state"], "mounted");
    assert_eq!(
        state["mount_config"],
        serde_json::json!({
            "sources": [high, low], "allow_other": false, "read_only": true,
            "packages": [{"root": package, "id": "custom"}]
        })
    );
    assert_eq!(
        state["worker_args"],
        serde_json::json!(["mount", "--foreground", "--config", frozen, "--read-only"])
    );
    let supervisor = recorded_process(&supervisor_file).expect("live supervisor");
    let mut worker = recorded_process(&worker_file).expect("live worker");
    let redirected_config = format!(
        "mountpoint = {:?}\nsources = [{:?}]\n",
        instance.redirect, redirected_source
    );

    for (delete_config, winner, active, hidden) in [
        (false, "winner after edit", "reserve", "other"),
        (true, "winner after deletion", "other", "reserve"),
    ] {
        if delete_config {
            std::fs::remove_file(&original).unwrap();
        } else {
            std::fs::write(&original, &redirected_config).unwrap();
        }
        std::fs::write(high.join("demo/resource.txt"), winner).unwrap();
        std::fs::write(
            high.join("demo/SKILL.md"),
            format!("---\nname: demo\ndescription: fixture\n---\n{winner}\n"),
        )
        .unwrap();
        std::fs::write(high.join("skillfs-views.toml"), views(active, hidden)).unwrap();
        assert_eq!(process_identity(worker.0).as_ref(), Some(&worker));
        // Kill the real worker while leaving its supervisor and stale FUSE
        // endpoint in place, exactly as an unexpected worker crash does.
        assert_eq!(unsafe { libc::kill(worker.0, libc::SIGKILL) }, 0);
        let deadline = std::time::Instant::now() + Duration::from_secs(45);
        loop {
            instance.remember_processes();
            if let Some(replacement) = recorded_process(&worker_file) {
                if replacement != worker
                    && process_identity(worker.0).as_ref() != Some(&worker)
                    && is_mounted(&instance.mount)
                    && content(&instance.mount, winner, active, hidden)
                {
                    worker = replacement;
                    break;
                }
            }
            assert!(
                std::time::Instant::now() < deadline,
                "worker did not recover (original config deleted: {delete_config}); {}",
                std::fs::read_to_string(runtime.join(format!("{id}.worker.log")))
                    .unwrap_or_default()
            );
            std::thread::sleep(Duration::from_millis(100));
        }
        assert_eq!(
            recorded_process(&supervisor_file).as_ref(),
            Some(&supervisor)
        );
        let output = Command::new("timeout")
            .args(["5s", bin_path(), "explain", "--mountpoint"])
            .arg(&instance.mount)
            .args(["--skill", hidden, "--format", "json"])
            .env("XDG_RUNTIME_DIR", &instance.runtime)
            .output()
            .expect("bounded runtime query after automatic recovery");
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let live: serde_json::Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(live["worker"]["pid"], worker.0);
        assert_eq!(live["selected"]["source"], serde_json::json!(low));
        assert_eq!(live["effective_default"], false);
        assert_eq!(std::fs::read(state_path).unwrap(), state_bytes);
        assert_eq!(std::fs::read(&frozen).unwrap(), frozen_bytes);
        assert!(!is_mounted(&instance.redirect));
        assert!(
            !instance.redirect.exists(),
            "must not follow redirected config"
        );
        if delete_config {
            assert!(!original.exists(), "must not recreate the user config");
        } else {
            assert_eq!(
                std::fs::read_to_string(&original).unwrap(),
                redirected_config
            );
        }
        assert_eq!(
            std::fs::read_to_string(high.join("demo/resource.txt")).unwrap(),
            winner
        );
        assert_eq!(
            std::fs::read_to_string(high.join("skillfs-views.toml")).unwrap(),
            views(active, hidden)
        );
    }

    let (status, output) = bounded(
        Command::new(bin_path())
            .arg("stop")
            .arg(&instance.mount)
            .env("XDG_RUNTIME_DIR", &instance.runtime),
        Duration::from_secs(15),
    )
    .expect("bounded managed stop");
    assert!(status.success(), "managed stop failed: {output}");
    assert!(output.contains("stopped managed mount"), "{output}");
    // Exceed the supervisor's five-second maximum backoff so a delayed
    // resurrection cannot pass as a successful stop.
    let deadline = std::time::Instant::now() + Duration::from_secs(7);
    loop {
        assert!(!is_mounted(&instance.mount));
        assert!(!is_mounted(&instance.redirect));
        for path in [state_path, &frozen, &worker_file, &supervisor_file] {
            assert!(!path.exists(), "stop left runtime file {}", path.display());
        }
        for identity in &instance.processes {
            assert_ne!(process_identity(identity.0).as_ref(), Some(identity));
        }
        if std::time::Instant::now() >= deadline {
            break;
        }
        std::thread::sleep(Duration::from_millis(100));
    }
}

#[test]
fn mount_file_aggregates_whole_skills_read_only() {
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable");
        return;
    }
    let temp = tempfile::tempdir().unwrap();
    let high = temp.path().join("high");
    let low = temp.path().join("low");
    let mount = temp.path().join("mount");
    for (root, name, body) in [
        (&high, "demo", "winner"),
        (&low, "demo", "shadowed"),
        (&low, "other", "second source"),
        (&low, "reserve", "secondary view"),
        (&low, "unassigned", "not assigned to a view"),
    ] {
        std::fs::create_dir_all(root.join(name)).unwrap();
        std::fs::write(
            root.join(name).join("SKILL.md"),
            format!("---\nname: {name}\ndescription: fixture\n---\n{body}\n"),
        )
        .unwrap();
        std::fs::write(root.join(name).join("resource.txt"), body).unwrap();
    }
    let views = "[[view]]\nname = 'default'\ndefault = true\nskills = ['demo', 'other']\n[[view]]\nname = 'reserve'\nskills = ['reserve']\n";
    std::fs::write(high.join("skillfs-views.toml"), views).unwrap();
    std::fs::write(
        low.join("skillfs-views.toml"),
        "[[view]]\nname = 'default'\ndefault = true\nskills = []\n",
    )
    .unwrap();
    std::fs::write(low.join("demo/low-only.txt"), "must not merge").unwrap();
    let config = temp.path().join("mount.toml");
    std::fs::write(
        &config,
        format!(
            "mountpoint = {:?}\nsources = [{:?}, {:?}]\n",
            mount, high, low
        ),
    )
    .unwrap();
    let log = std::fs::File::create(temp.path().join("mount.log")).unwrap();
    let mut child = RunningMount(
        Command::new(bin_path())
            .args(["mount", "--config"])
            .arg(&config)
            .arg("--foreground")
            .stderr(log)
            .stdout(std::process::Stdio::null())
            .spawn()
            .unwrap(),
        mount.clone(),
    );
    assert!(
        child.wait_until_mounted(),
        "{}",
        std::fs::read_to_string(temp.path().join("mount.log")).unwrap()
    );
    let skill = mount.join("skills/demo");
    assert!(
        std::fs::read_to_string(skill.join("SKILL.md"))
            .unwrap()
            .contains("winner")
    );
    assert_eq!(
        std::fs::read_to_string(skill.join("resource.txt")).unwrap(),
        "winner"
    );
    assert_eq!(
        std::fs::read_to_string(mount.join("skills/other/resource.txt")).unwrap(),
        "second source"
    );
    assert!(!skill.join("low-only.txt").exists());
    let visible: Vec<_> = std::fs::read_dir(mount.join("skills"))
        .unwrap()
        .map(|entry| entry.unwrap().file_name())
        .collect();
    assert!(visible.iter().any(|name| name == "unassigned"));
    assert!(!visible.iter().any(|name| name == "reserve"));
    assert_eq!(
        std::fs::read_to_string(mount.join("skills/unassigned/resource.txt")).unwrap(),
        "not assigned to a view"
    );
    assert_eq!(
        std::fs::read_to_string(high.join("skillfs-views.toml")).unwrap(),
        views
    );
    let discovery = std::fs::read_to_string(mount.join("skills/skill-discover/SKILL.md")).unwrap();
    assert!(discovery.contains(&mount.join("skills/reserve").display().to_string()));
    for result in [
        std::fs::write(skill.join("resource.txt"), "changed"),
        std::fs::remove_file(skill.join("resource.txt")),
        std::fs::create_dir(mount.join("skills/new")),
        std::fs::rename(skill.join("resource.txt"), skill.join("renamed")),
    ] {
        assert_eq!(result.unwrap_err().raw_os_error(), Some(libc::EROFS));
    }
    assert_eq!(
        std::fs::read_to_string(high.join("demo/resource.txt")).unwrap(),
        "winner"
    );
    drop(child);
    assert!(!is_mounted(&mount));
}

#[test]
fn package_mount_refuses_overlaps_and_hard_links() {
    use std::fs;
    let temp = tempfile::tempdir().unwrap();
    let root = temp.path();
    let config = root.join("mount.toml");
    let package = root.join("reports");
    let mount = root.join("mount");
    let legacy = root.join("legacy");
    fs::create_dir_all(package.join("nested")).unwrap();
    fs::create_dir(&legacy).unwrap();
    fs::write(package.join("plugin.json"), PLUGIN).unwrap();
    std::os::unix::fs::symlink(&package, root.join("alias")).unwrap();
    let rejected = |text: String, expected: &str| {
        fs::write(&config, text).unwrap();
        let out = Command::new(bin_path())
            .args(["explain", "--config"])
            .arg(&config)
            .output()
            .unwrap();
        let message = format!(
            "{}{}",
            String::from_utf8_lossy(&out.stdout),
            String::from_utf8_lossy(&out.stderr)
        );
        assert!(
            !out.status.success() && message.contains(expected),
            "{message}"
        );
    };
    let spec = format!("mountpoint = {mount:?}\n[[packages]]\nroot = {package:?}\n");
    for alias in [root.join("alias"), package.join("nested")] {
        rejected(format!("{spec}[[packages]]\nroot = {alias:?}"), "overlap");
        rejected(format!("sources = [{alias:?}]\n{spec}"), "overlap");
    }
    rejected(
        format!(
            "mountpoint = {:?}\n[[packages]]\nroot = {package:?}",
            root.join("alias/view")
        ),
        "overlap",
    );
    fs::hard_link(package.join("plugin.json"), legacy.join("alias")).unwrap();
    rejected(spec, "hard-linked");
    assert!(!mount.exists());
}

const PLUGIN: &str =
    r#"{"$schema":"https://agent-plugins.org/schemas/1.0.0/plugin.schema.json","name":"reports"}"#;

#[test]
fn packages_keep_fixed_documents_and_isolate_writable_sources() {
    use std::fs;
    use std::io::Read;
    use std::os::unix::fs::{PermissionsExt, symlink};
    if !fuse_available() {
        eprintln!("SKIP: FUSE unavailable");
        return;
    }
    for mixed in [false, true] {
        let temp = tempfile::tempdir().unwrap();
        let root = temp.path();
        let config = root.join("mount.toml");
        let mount = root.join("mount");
        let package = root.join("reports");
        let legacy = root.join("legacy");
        let payload = package.join(".payload");
        let skill = payload.join("skills/demo");
        fs::create_dir_all(skill.join(".skill-meta")).unwrap();
        fs::write(skill.join(".skill-meta/state"), "private").unwrap();
        fs::create_dir_all(package.join("skill-discover")).unwrap();
        fs::write(package.join("skill-discover/extra.md"), "private").unwrap();
        fs::create_dir_all(package.join("bin")).unwrap();
        fs::create_dir_all(package.join("runtime.v1")).unwrap();
        fs::create_dir_all(package.join(".payload/skills/invalid")).unwrap();
        fs::write(package.join(".payload/skills/invalid/SKILL.md"), "invalid").unwrap();
        fs::write(payload.join("manifest"), PLUGIN).unwrap();
        symlink(".payload/manifest", package.join("plugin.json")).unwrap();
        symlink(".payload/skills", package.join("skills")).unwrap();
        let text = "---\nname: demo\ndescription: Package\n---\noriginal\n";
        fs::write(payload.join("document"), text).unwrap();
        symlink("../../document", skill.join("SKILL.md")).unwrap();
        symlink("../../bin/server", skill.join("server")).unwrap();
        symlink("../../.payload/document", skill.join("hidden")).unwrap();
        fs::write(package.join("bin/server"), "#!/bin/sh\necho mounted\n").unwrap();
        fs::set_permissions(
            package.join("bin/server"),
            fs::Permissions::from_mode(0o755),
        )
        .unwrap();
        let private = package.join("bin/private");
        fs::write(&private, "secret").unwrap();
        fs::set_permissions(&private, fs::Permissions::from_mode(0o000)).unwrap();
        let mcp = r#"{"$schema":"https://agent-plugins.org/schemas/1.0.0/mcp.schema.json","mcpServers":{"ok":{"type":"stdio","command":"./bin/server"},"bad":{"type":"stdio","command":"./runtime.v1/hidden"}}}"#;
        fs::write(package.join("mcp.json"), mcp).unwrap();
        let mut spec = format!("mountpoint = {mount:?}\n");
        if mixed {
            fs::create_dir_all(legacy.join("demo")).unwrap();
            fs::write(
                legacy.join("demo/SKILL.md"),
                text.replace("original", "legacy"),
            )
            .unwrap();
            spec.push_str(&format!("sources = [{legacy:?}]\n"));
        }
        spec.push_str(&format!(
            "[[packages]]\nroot = {package:?}\nid = 'custom'\n"
        ));
        fs::write(&config, spec).unwrap();
        let mut child = RunningMount(
            Command::new(bin_path())
                .args(["mount", "--foreground", "--config"])
                .arg(&config)
                .spawn()
                .unwrap(),
            mount.clone(),
        );
        assert!(child.wait_until_mounted());
        let view = mount.join("plugins/custom");
        let doc = view.join("skills/demo/SKILL.md");
        assert!(!view.join(".payload").exists());
        assert!(!view.join("runtime.v1").exists());
        assert!(!view.join("skills/invalid").exists());
        assert!(!view.join("skills/demo/hidden").exists());
        let meta = view.join("skills/demo/.skill-meta");
        assert!(!meta.join("state").exists());
        assert!(
            fs::read_dir(view.join("skills/demo"))
                .unwrap()
                .all(|entry| entry.unwrap().file_name() != ".skill-meta")
        );
        let errno = if mixed { libc::EACCES } else { libc::EROFS };
        assert_eq!(
            fs::create_dir(&meta).unwrap_err().raw_os_error(),
            Some(errno)
        );
        if !mixed {
            assert!(!mount.join("skills/skill-discover/extra.md").exists());
        }
        assert!(fs::read_dir(&view).unwrap().all(|entry| {
            !entry
                .unwrap()
                .file_name()
                .to_string_lossy()
                .starts_with('.')
        }));
        assert_eq!(
            Command::new(view.join("skills/demo/server"))
                .output()
                .unwrap()
                .stdout,
            b"mounted\n"
        );
        let private = view.join("bin/private");
        assert_eq!(fs::metadata(&private).unwrap().len(), 6);
        assert!(
            fs::read_dir(view.join("bin"))
                .unwrap()
                .any(|entry| entry.unwrap().file_name() == "private")
        );
        if fs::File::open(package.join("bin/private")).is_err() {
            assert_eq!(
                fs::read(&private).unwrap_err().raw_os_error(),
                Some(libc::EACCES)
            );
        }
        let mut open = fs::File::open(&doc).unwrap();
        fs::write(payload.join("document"), "changed").unwrap();
        assert_eq!(fs::read_to_string(&doc).unwrap(), "changed");
        let mut pinned = String::new();
        open.read_to_string(&mut pinned).unwrap();
        assert_eq!(pinned, text);
        drop(open);
        fs::remove_file(package.join("plugin.json")).unwrap();
        fs::write(package.join("mcp.json"), "{}").unwrap();
        assert_eq!(
            fs::read_to_string(view.join("plugin.json")).unwrap(),
            PLUGIN
        );
        assert_eq!(fs::read_to_string(view.join("mcp.json")).unwrap(), mcp);
        assert_eq!(
            fs::metadata(view.join("mcp.json")).unwrap().len(),
            mcp.len() as u64
        );
        for result in [
            fs::write(&doc, "denied"),
            fs::create_dir(view.join("new")),
            fs::remove_file(view.join("bin/server")),
        ] {
            assert_eq!(result.unwrap_err().raw_os_error(), Some(libc::EROFS));
        }
        assert_eq!(mount.join(".skillfs-inbox").exists(), mixed);
        if mixed {
            assert!(
                fs::read_to_string(mount.join("skills/demo/SKILL.md"))
                    .unwrap()
                    .contains("legacy")
            );
            fs::write(mount.join("skills/demo/new"), "legacy").unwrap();
            assert_eq!(
                fs::read_to_string(legacy.join("demo/new")).unwrap(),
                "legacy"
            );
            assert!(!skill.join("new").exists());
        }
        fs::hard_link(package.join("bin/server"), root.join("extra")).unwrap();
        assert_eq!(
            fs::read(view.join("bin/server"))
                .unwrap_err()
                .raw_os_error(),
            Some(libc::EPERM)
        );
        fs::write(payload.join("document"), [0xff]).unwrap();
        assert_eq!(
            fs::read(&doc).unwrap_err().raw_os_error(),
            Some(libc::EILSEQ)
        );
        assert!(
            fs::read_dir(view.join("skills/demo"))
                .unwrap()
                .any(|entry| entry.unwrap().file_name() == "SKILL.md")
        );
        fs::write(
            payload.join("document"),
            vec![b'x'; skillfs_core::DEFAULT_MAX_SKILL_SIZE + 1],
        )
        .unwrap();
        assert_eq!(
            fs::read(&doc).unwrap_err().raw_os_error(),
            Some(libc::EFBIG)
        );
        fs::remove_file(skill.join("SKILL.md")).unwrap();
        symlink(root.join("mount.toml"), skill.join("SKILL.md")).unwrap();
        assert!(fs::read(&doc).is_err());
        drop(child);
        assert!(!is_mounted(&mount));
    }
}

struct RunningMount(Child, std::path::PathBuf);
impl RunningMount {
    fn terminate(&mut self) -> std::process::ExitStatus {
        assert!(
            Command::new("kill")
                .args(["-TERM", &self.0.id().to_string()])
                .status()
                .unwrap()
                .success()
        );
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        loop {
            if let Some(status) = self.0.try_wait().unwrap() {
                return status;
            }
            assert!(std::time::Instant::now() < deadline, "SIGTERM did not exit");
            std::thread::sleep(Duration::from_millis(50));
        }
    }

    fn wait_until_mounted(&mut self) -> bool {
        // Allow 30 seconds for the CLI's environment probe on loaded hosts.
        for _ in 0..600 {
            if is_mounted(&self.1) || self.0.try_wait().unwrap().is_some() {
                break;
            }
            std::thread::sleep(Duration::from_millis(50));
        }
        is_mounted(&self.1)
    }
}

impl Drop for RunningMount {
    fn drop(&mut self) {
        if matches!(self.0.try_wait(), Ok(Some(_))) {
            force_unmount(&self.1);
        } else {
            stop_mount_child(&mut self.0, &self.1);
            let _ = self.0.wait();
        }
    }
}

#[test]
#[ignore = "requires CAP_SYS_ADMIN and FUSE; run in a disposable Linux container"]
fn ledger_backed_file_activation_serves_snapshots() {
    use std::fs;
    use std::os::unix::fs::PermissionsExt;

    for (layout, id) in [("flat", "notes"), ("hermes", "apple/notes")] {
        let root = non_tmp_socket_dir();
        fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let source = root.path().join("source");
        let backing = root.path().join("backing");
        let skill = source.join(id);
        let target = ".skill-meta/versions/v000001.snapshot";
        let snapshot = "---\nname: notes\ndescription: frozen\n---\nsnapshot body\n";
        fs::create_dir_all(skill.join(target)).unwrap();
        fs::write(skill.join(target).join("SKILL.md"), snapshot).unwrap();
        fs::write(skill.join("SKILL.md"), "---\nname: notes\n---\nlive\n").unwrap();
        fs::write(
            skill.join(".skill-meta/activation.json"),
            format!(r#"{{"schemaVersion":1,"target":"{target}"}}"#),
        )
        .unwrap();

        let mut child = RunningMount(
            Command::new(bin_path())
                .arg("mount")
                .arg(&source)
                .arg(&source)
                .args([
                    "--foreground",
                    "--security",
                    "--activation-mode",
                    "file",
                    "--skill-layout",
                    layout,
                    "--ledger-backing-root",
                ])
                .arg(&backing)
                .arg("--activation-events-log")
                .arg(root.path().join("events.jsonl"))
                .spawn()
                .unwrap(),
            source.clone(),
        );
        assert!(child.wait_until_mounted());
        assert!(
            fs::read_dir(skill.parent().unwrap())
                .unwrap()
                .any(|entry| entry.unwrap().file_name() == "notes")
        );
        assert!(fs::metadata(&skill).unwrap().is_dir());
        assert!(
            fs::read_to_string(skill.join("SKILL.md"))
                .unwrap()
                .contains("snapshot body")
        );
        let updated = "---\nname: notes\ndescription: updated\n---\nnew body\n";
        fs::write(skill.join("SKILL.md"), updated).unwrap();
        let live = backing.join(id);
        assert_eq!(fs::read_to_string(live.join("SKILL.md")).unwrap(), updated);
        assert_eq!(
            fs::read_to_string(live.join(target).join("SKILL.md")).unwrap(),
            snapshot
        );
        drop(child);
        assert!(!is_mounted(&source) && !is_mounted(&backing));
    }
}

#[test]
#[ignore = "requires CAP_SYS_ADMIN and FUSE; run in a disposable Linux container"]
fn rejected_worker_releases_backing_under_foreign_fuse() {
    use std::os::unix::fs::PermissionsExt;

    let root = non_tmp_socket_dir();
    std::fs::set_permissions(root.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
    let source = root.path().join("source");
    let mount = root.path().join("mount");
    let backing = root.path().join("backing");
    std::fs::create_dir(&source).unwrap();
    let runtime = root.path().join("worker");
    std::fs::create_dir_all(runtime.join("skillfs")).unwrap();
    let owner = |command: &str| {
        let mut cmd = Command::new(bin_path());
        cmd.arg(command).env("XDG_RUNTIME_DIR", root.path());
        if command == "mount" {
            cmd.arg("--managed").arg(&source);
        }
        cmd.arg(&mount).output().unwrap()
    };
    let started = owner("mount");
    assert!(
        started.status.success(),
        "{}",
        String::from_utf8_lossy(&started.stderr)
    );

    // Invoke the foreground worker directly to exercise occupancy after the
    // supervisor's preflight and before this worker publishes its FUSE mount.
    let rejected = Command::new("timeout")
        .args(["-k", "1", "15", bin_path(), "mount", "--foreground"])
        .arg(&source)
        .arg(&mount)
        .args([
            "--security",
            "--activation-mode",
            "file",
            "--ledger-backing-root",
        ])
        .arg(&backing)
        .env("XDG_RUNTIME_DIR", &runtime)
        .env("SKILLFS_MANAGED_FSNAME", "skillfs-rejected")
        .output()
        .unwrap();
    let still_serving = mount.join("skills").is_dir();
    let released = !is_mounted(&backing) && !backing.exists();
    if !released {
        force_unmount(&backing);
    }
    let stopped = owner("stop");
    assert!(
        stopped.status.success(),
        "{}",
        String::from_utf8_lossy(&stopped.stderr)
    );
    let stderr = String::from_utf8_lossy(&rejected.stderr);
    assert_eq!(rejected.status.code(), Some(1), "{stderr}");
    assert!(stderr.contains("is occupied"), "{stderr}");
    assert!(still_serving, "the original FUSE mount must keep serving");
    assert!(
        released,
        "worker must release its bind and directory before exit"
    );
}

#[test]
#[ignore = "requires CAP_SYS_ADMIN and FUSE; run in a disposable Linux container"]
fn managed_stop_preserves_backing_root_when_fuse_is_busy() {
    assert!(fuse_available(), "this regression requires FUSE");

    fn kill_fixture_process(pid: &str) {
        let pid = pid.trim();
        assert!(
            Command::new("kill")
                .args(["-KILL", pid])
                .status()
                .unwrap()
                .success()
        );
        let proc_dir = std::path::PathBuf::from(format!("/proc/{pid}"));
        let deadline = std::time::Instant::now() + Duration::from_secs(5);
        while proc_dir.exists() {
            assert!(
                std::time::Instant::now() < deadline,
                "PID {pid} was not reaped"
            );
            std::thread::sleep(Duration::from_millis(20));
        }
    }

    struct ManagedMount {
        root: tempfile::TempDir,
        mount: std::path::PathBuf,
        backing: std::path::PathBuf,
        replacement_backing: std::path::PathBuf,
        holder: Option<Child>,
        stopper: Option<Child>,
    }
    impl Drop for ManagedMount {
        fn drop(&mut self) {
            if let Some(mut holder) = self.holder.take() {
                let _ = holder.kill();
                let _ = holder.wait();
            }
            if let Some(mut stopper) = self.stopper.take() {
                let _ = stopper.kill();
                let _ = stopper.wait();
            }
            let _ = Command::new(bin_path())
                .arg("stop")
                .arg(&self.mount)
                .env("XDG_RUNTIME_DIR", self.root.path().join("runtime"))
                .output();
            force_unmount(&self.mount);
            for backing in [&self.backing, &self.replacement_backing] {
                if is_mounted(backing) {
                    let _ = Command::new("umount").arg(backing).output();
                }
                assert!(!is_mounted(backing), "test backing bind leaked");
            }
            assert!(!is_mounted(&self.mount), "test FUSE mount leaked");
        }
    }

    // Delay release past clear_mount's old three-second retry window.
    for (busy, release_after_failure) in [
        (false, None),
        (true, Some(Duration::ZERO)),
        (true, Some(Duration::from_secs(4))),
        (true, None),
    ] {
        for operation in ["stop", "orphan", "supervisor", "backing", "lost-worker"] {
            let hold_backing = matches!(operation, "backing" | "lost-worker");
            if hold_backing && !(busy && release_after_failure.is_none()) {
                continue;
            }
            let root = non_tmp_socket_dir();
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(root.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
            let source = root.path().join("source");
            let mount = root.path().join("mount");
            let backing = root.path().join("backing");
            let socket = root.path().join("control.sock");
            let worker_file = root.path().join("worker.pid");
            std::fs::create_dir_all(source.join("demo")).unwrap();
            std::fs::create_dir(root.path().join("runtime")).unwrap();
            let skill = "---\nname: demo\ndescription: stop probe\n---\nbody\n";
            std::fs::write(source.join("demo/SKILL.md"), skill).unwrap();
            let mut instance = ManagedMount {
                root,
                mount,
                backing,
                replacement_backing: source.parent().unwrap().join("replacement-backing"),
                holder: None,
                stopper: None,
            };
            let output = Command::new(bin_path())
                .arg("mount")
                .arg(&source)
                .arg("mount")
                .current_dir(instance.root.path())
                .args([
                    "--security",
                    "--activation-mode",
                    "file",
                    "--skill-layout",
                    "flat",
                ])
                .arg("--ledger-backing-root")
                .arg(&instance.backing)
                .arg("--control-socket")
                .arg(&socket)
                .args(["--trusted-peer-exe", &test_exe()])
                .arg("--pid-file")
                .arg(&worker_file)
                .arg("--managed")
                .env("XDG_RUNTIME_DIR", instance.root.path().join("runtime"))
                .output()
                .unwrap();
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
            assert!(is_mounted(&instance.mount));
            assert!(is_mounted(&instance.backing));
            let worker = std::fs::read_to_string(worker_file).unwrap();

            if busy {
                // Command::spawn returns only after the child's chdir succeeds,
                // so the mount is already held when stop starts (no timing sleep).
                instance.holder = Some(
                    Command::new("sleep")
                        .arg("60")
                        .current_dir(if hold_backing {
                            instance.backing.clone()
                        } else {
                            instance.mount.join("skills")
                        })
                        .spawn()
                        .unwrap(),
                );
            }
            let runtime = instance.root.path().join("runtime/skillfs");
            let supervisor_file = std::fs::read_dir(&runtime)
                .unwrap()
                .map(Result::unwrap)
                .find(|e| e.file_name().to_string_lossy().ends_with(".supervisor.pid"))
                .unwrap()
                .path();
            let supervisor = std::fs::read_to_string(&supervisor_file).unwrap();
            if operation == "orphan" {
                kill_fixture_process(&supervisor);
            }
            let mut command = Command::new(bin_path());
            if operation == "orphan" {
                command
                    .arg("mount")
                    .arg(&source)
                    .arg(&instance.mount)
                    .args([
                        "--security",
                        "--activation-mode",
                        "file",
                        "--skill-layout",
                        "flat",
                    ])
                    .arg("--ledger-backing-root")
                    .arg(&instance.replacement_backing)
                    .arg("--managed");
            } else if operation == "supervisor" {
                command = Command::new("kill");
                command.args(["-TERM", supervisor.trim()]);
            } else {
                command.arg("stop").arg(&instance.mount);
            }
            let started = std::time::Instant::now();
            instance.stopper = Some(
                command
                    .env("XDG_RUNTIME_DIR", instance.root.path().join("runtime"))
                    .stdout(std::process::Stdio::piped())
                    .stderr(std::process::Stdio::piped())
                    .spawn()
                    .unwrap(),
            );
            if let Some(delay) = release_after_failure {
                let deadline = std::time::Instant::now() + Duration::from_secs(5);
                loop {
                    let logs: String =
                        std::fs::read_dir(instance.root.path().join("runtime/skillfs"))
                            .unwrap()
                            .filter_map(Result::ok)
                            .filter(|e| e.file_name().to_string_lossy().ends_with(".worker.log"))
                            .filter_map(|e| std::fs::read_to_string(e.path()).ok())
                            .collect();
                    // The old early-Drop warning and the retained worker's failed
                    // unmount warning both prove the first unmount was attempted.
                    if logs.contains("leaving backing root in place: FUSE mount still active")
                        || logs.contains("signal-triggered FUSE unmount failed")
                    {
                        assert!(is_mounted(&instance.mount));
                        assert!(is_mounted(&instance.backing));
                        break;
                    }
                    assert!(
                        std::time::Instant::now() < deadline,
                        "no failed unmount observed: {logs}"
                    );
                    std::thread::sleep(Duration::from_millis(20));
                }
                if let Some(remaining) = delay.checked_sub(started.elapsed()) {
                    std::thread::sleep(remaining);
                }
                assert!(is_mounted(&instance.mount));
                assert!(is_mounted(&instance.backing));
                let mut holder = instance.holder.take().unwrap();
                holder.kill().unwrap();
                holder.wait().unwrap();
            }
            let output = instance.stopper.take().unwrap().wait_with_output().unwrap();
            if operation == "supervisor" && !(busy && release_after_failure.is_none()) {
                let deadline = std::time::Instant::now() + Duration::from_secs(15);
                while supervisor_file.exists() {
                    assert!(
                        std::time::Instant::now() < deadline,
                        "supervisor shutdown timed out"
                    );
                    std::thread::sleep(Duration::from_millis(20));
                }
            }
            if busy && release_after_failure.is_none() {
                if operation != "supervisor" {
                    assert_eq!(output.status.code(), Some(1));
                    let expected = if hold_backing {
                        "shutdown"
                    } else {
                        "failed to unmount"
                    };
                    assert!(
                        String::from_utf8_lossy(&output.stderr).contains(expected),
                        "{}",
                        String::from_utf8_lossy(&output.stderr)
                    );
                }
                assert_eq!(is_mounted(&instance.mount), !hold_backing);
                if operation == "stop" {
                    assert!(
                        probe_control_socket(&socket)
                            .as_deref()
                            .is_some_and(response_is_authenticated_pong),
                        "the live FUSE session must still serve control requests"
                    );
                }
                assert!(
                    is_mounted(&instance.backing),
                    "live backing alias must remain"
                );
                assert_eq!(
                    std::fs::read_to_string(instance.backing.join("demo/SKILL.md")).unwrap(),
                    skill
                );
                let retry_stop = || {
                    Command::new(bin_path())
                        .arg("stop")
                        .arg(&instance.mount)
                        .env("XDG_RUNTIME_DIR", instance.root.path().join("runtime"))
                        .output()
                        .unwrap()
                };
                if operation == "lost-worker" {
                    kill_fixture_process(&worker);
                    assert!(
                        !retry_stop().status.success(),
                        "a held backing mount is pending cleanup"
                    );
                    assert!(is_mounted(&instance.backing));
                }
                let mut holder = instance.holder.take().unwrap();
                holder.kill().unwrap();
                holder.wait().unwrap();
                let retry = retry_stop();
                assert!(
                    retry.status.success(),
                    "{}",
                    String::from_utf8_lossy(&retry.stderr)
                );
                assert!(!is_mounted(&instance.mount));
                assert!(!is_mounted(&instance.backing));
                assert!(
                    !instance.backing.exists(),
                    "stop retry must release the created backing"
                );
            } else {
                assert!(
                    output.status.success(),
                    "{}",
                    String::from_utf8_lossy(&output.stderr)
                );
                assert_eq!(is_mounted(&instance.mount), operation == "orphan");
                assert_eq!(
                    is_mounted(&instance.replacement_backing),
                    operation == "orphan"
                );
                assert!(!is_mounted(&instance.backing));
                assert!(
                    !instance.backing.exists(),
                    "successful stop must remove created backing"
                );
            }
            assert_eq!(
                std::fs::read_to_string(source.join("demo/SKILL.md")).unwrap(),
                skill
            );
            drop(instance);
        }
    }
}
