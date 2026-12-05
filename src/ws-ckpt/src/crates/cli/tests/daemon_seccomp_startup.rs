//! Process-level startup regression tests for fail-closed seccomp installation (#11371).
//!
//! Spawns the real `ws-ckpt daemon` binary (`CARGO_BIN_EXE_ws-ckpt`) with no
//! production test hooks: failure injection installs a narrow classic BPF
//! seccomp filter in `pre_exec` that makes the kernel deny `SYS_seccomp` (and
//! `prctl(PR_SET_SECCOMP)`) with `EPERM`, exercising the full CLI ->
//! `run_daemon` -> `seccomp::apply_seccomp_filter` error path and asserting
//! exit status 1 with no ready Unix socket alongside a normal startup control.

#![cfg(target_os = "linux")]

use std::io;
use std::os::unix::net::UnixStream;
use std::os::unix::process::CommandExt;
use std::path::{Path, PathBuf};
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use ws_ckpt_common::{CONFIG_FILE_PATH, DEFAULT_STATE_DIR, LOCKFILE_NAME};

#[repr(C)]
#[derive(Clone, Copy)]
struct SockFilter {
    code: u16,
    jt: u8,
    jf: u8,
    k: u32,
}

#[repr(C)]
struct SockFprog {
    len: u16,
    filter: *const SockFilter,
}

const BPF_LD: u16 = 0x00;
const BPF_W: u16 = 0x00;
const BPF_ABS: u16 = 0x20;
const BPF_JMP: u16 = 0x05;
const BPF_JEQ: u16 = 0x10;
const BPF_K: u16 = 0x00;
const BPF_RET: u16 = 0x06;
const SECCOMP_RET_ALLOW: u32 = 0x7fff_0000;
const SECCOMP_RET_ERRNO: u32 = 0x0005_0000;

/// Build a minimal cBPF filter that returns `EPERM` on `seccomp(2)` and
/// `prctl(PR_SET_SECCOMP, ...)` while allowing every other syscall.
fn deny_seccomp_install_filter() -> [SockFilter; 9] {
    // Little-endian offsets into `struct seccomp_data`:
    //   0: nr (u32)
    //  16: args[0] low u32
    //  20: args[0] high u32
    [
        // 0: load seccomp_data.nr
        SockFilter {
            code: BPF_LD | BPF_W | BPF_ABS,
            jt: 0,
            jf: 0,
            k: 0,
        },
        // 1: if nr == SYS_seccomp -> jump to 7 (DENY), else 2
        SockFilter {
            code: BPF_JMP | BPF_JEQ | BPF_K,
            jt: 5,
            jf: 0,
            k: libc::SYS_seccomp as u32,
        },
        // 2: if nr == SYS_prctl -> 3, else jump to 8 (ALLOW)
        SockFilter {
            code: BPF_JMP | BPF_JEQ | BPF_K,
            jt: 0,
            jf: 5,
            k: libc::SYS_prctl as u32,
        },
        // 3: load args[0] low 32 bits
        SockFilter {
            code: BPF_LD | BPF_W | BPF_ABS,
            jt: 0,
            jf: 0,
            k: 16,
        },
        // 4: if args[0] low == PR_SET_SECCOMP -> 5, else jump to 8 (ALLOW)
        SockFilter {
            code: BPF_JMP | BPF_JEQ | BPF_K,
            jt: 0,
            jf: 3,
            k: libc::PR_SET_SECCOMP as u32,
        },
        // 5: load args[0] high 32 bits
        SockFilter {
            code: BPF_LD | BPF_W | BPF_ABS,
            jt: 0,
            jf: 0,
            k: 20,
        },
        // 6: if args[0] high == 0 -> 7 (DENY), else 8 (ALLOW)
        SockFilter {
            code: BPF_JMP | BPF_JEQ | BPF_K,
            jt: 0,
            jf: 1,
            k: 0,
        },
        // 7: DENY with EPERM
        SockFilter {
            code: BPF_RET | BPF_K,
            jt: 0,
            jf: 0,
            k: SECCOMP_RET_ERRNO | (libc::EPERM as u32),
        },
        // 8: ALLOW
        SockFilter {
            code: BPF_RET | BPF_K,
            jt: 0,
            jf: 0,
            k: SECCOMP_RET_ALLOW,
        },
    ]
}

fn install_deny_seccomp_filter(filter: &[SockFilter; 9]) -> io::Result<()> {
    let prog = SockFprog {
        len: filter.len() as u16,
        filter: filter.as_ptr(),
    };
    let ret = unsafe { libc::prctl(libc::PR_SET_NO_NEW_PRIVS, 1, 0, 0, 0) };
    if ret != 0 {
        return Err(io::Error::last_os_error());
    }
    let ret = unsafe {
        libc::prctl(
            libc::PR_SET_SECCOMP,
            libc::SECCOMP_MODE_FILTER,
            &prog as *const SockFprog,
        )
    };
    if ret != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(())
}

fn render_pinned_btrfs_base_config(mount_path: &Path) -> String {
    let escaped = mount_path
        .to_str()
        .expect("utf-8 mount path")
        .replace('\\', "\\\\")
        .replace('"', "\\\"");
    format!(
        "[backend]\ntype = \"btrfs-base\"\n\n[backend.btrfs-base]\nbtrfs_mount = \"{escaped}\"\n"
    )
}

fn remove_path_if_present(path: &Path) -> io::Result<()> {
    match path.symlink_metadata() {
        Ok(meta) if meta.is_dir() => std::fs::remove_dir_all(path),
        Ok(_) => std::fs::remove_file(path),
        Err(err) if err.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(err) => Err(err),
    }
}

/// Independent RAII guard that backs up an existing host file/directory on the
/// same filesystem immediately upon construction and restores it on drop.
///
/// Because the guard exists immediately after the rename, any subsequent setup
/// failure or panic restores the original path during unwinding. If restoration
/// itself fails, the backup `TempDir` is kept on disk (`TempDir::keep`) instead
/// of being deleted so the original state/config is never destroyed.
struct PathBackupGuard {
    target: PathBuf,
    backup: Option<PathBuf>,
    backup_root: Option<tempfile::TempDir>,
}

impl PathBackupGuard {
    fn capture(target: PathBuf) -> io::Result<Self> {
        if target.symlink_metadata().is_err() {
            return Ok(Self {
                target,
                backup: None,
                backup_root: None,
            });
        }
        let parent = target.parent().ok_or_else(|| {
            io::Error::new(
                io::ErrorKind::InvalidInput,
                format!("target {:?} has no parent directory", target),
            )
        })?;
        let backup_root = tempfile::tempdir_in(parent)?;
        let backup_path = backup_root.path().join("backup");
        std::fs::rename(&target, &backup_path)?;
        Ok(Self {
            target,
            backup: Some(backup_path),
            backup_root: Some(backup_root),
        })
    }

    fn backup_path(&self) -> Option<&Path> {
        self.backup.as_deref()
    }

    fn restore_with<F>(&mut self, mut rename_fn: F) -> io::Result<()>
    where
        F: FnMut(&Path, &Path) -> io::Result<()>,
    {
        let Some(backup_path) = self.backup.clone() else {
            return remove_path_if_present(&self.target);
        };
        remove_path_if_present(&self.target)?;
        rename_fn(&backup_path, &self.target)?;
        self.backup = None;
        let _ = self.backup_root.take();
        Ok(())
    }

    fn preserve_on_restore_error(&mut self, err: &io::Error) -> Option<PathBuf> {
        if let Some(root) = self.backup_root.take() {
            let kept = root.keep();
            eprintln!(
                "WARNING: failed to restore {:?}: {err}; backup preserved at {:?}",
                self.target, kept
            );
            Some(kept)
        } else {
            None
        }
    }
}

impl Drop for PathBackupGuard {
    fn drop(&mut self) {
        if let Err(err) = self.restore_with(|src, dst| std::fs::rename(src, dst)) {
            let _ = self.preserve_on_restore_error(&err);
        }
    }
}

fn run_cmd(program: &str, args: &[&str]) -> String {
    let out = Command::new(program)
        .args(args)
        .output()
        .unwrap_or_else(|e| panic!("failed to spawn {program} {args:?}: {e}"));
    assert!(
        out.status.success(),
        "{program} {args:?} failed (status {:?}): stdout={} stderr={}",
        out.status,
        String::from_utf8_lossy(&out.stdout),
        String::from_utf8_lossy(&out.stderr)
    );
    String::from_utf8_lossy(&out.stdout).trim().to_string()
}

/// RAII guard for the temporary loop-backed Btrfs mount so `umount` and
/// `losetup -d` run even if a later setup step fails.
struct LoopBtrfsMount {
    mount_path: PathBuf,
    loop_dev: Option<String>,
    mounted: bool,
}

impl LoopBtrfsMount {
    fn create(img_path: &Path, mount_path: PathBuf) -> Self {
        std::fs::create_dir_all(&mount_path).expect("create mount dir");
        let mut guard = Self {
            mount_path,
            loop_dev: None,
            mounted: false,
        };
        let img_str = img_path.to_str().expect("utf-8 img path");
        let mnt_str = guard.mount_path.to_str().expect("utf-8 mount path");
        run_cmd("truncate", &["-s", "256M", img_str]);
        let loop_dev = run_cmd("losetup", &["--find", "--show", img_str]);
        guard.loop_dev = Some(loop_dev.clone());
        run_cmd("mkfs.btrfs", &["-f", &loop_dev]);
        run_cmd("mount", &[&loop_dev, mnt_str]);
        guard.mounted = true;
        guard
    }
}

impl Drop for LoopBtrfsMount {
    fn drop(&mut self) {
        if self.mounted {
            let _ = Command::new("umount").arg(&self.mount_path).status();
        }
        if let Some(ref dev) = self.loop_dev {
            let _ = Command::new("losetup").args(["-d", dev]).status();
        }
    }
}

/// Self-contained loop-Btrfs fixture that installs independent restoration
/// guards for `/var/lib/ws-ckpt` and `/etc/ws-ckpt/config.toml` before any
/// subsequent fallible setup and explicitly pins `btrfs-base` to the fixture's
/// mount point so host config/state never interfere.
struct PrivilegedDaemonFixture {
    // Field drop order is declaration order:
    // 1. unmount & detach loop device
    // 2. restore /var/lib/ws-ckpt
    // 3. restore /etc/ws-ckpt/config.toml (or remove newly created /etc/ws-ckpt)
    // 4. remove temporary backing directory
    mount: LoopBtrfsMount,
    _state_guard: PathBackupGuard,
    _config_guard: PathBackupGuard,
    socket_path: PathBuf,
    _tempdir: tempfile::TempDir,
}

impl PrivilegedDaemonFixture {
    fn new() -> Self {
        assert_eq!(
            unsafe { libc::geteuid() },
            0,
            "daemon_seccomp_startup privileged test must be run as root"
        );
        assert!(
            !Path::new("/run/ws-ckpt/ws-ckpt.sock").exists(),
            "refusing to run while a live ws-ckpt daemon socket exists at /run/ws-ckpt/ws-ckpt.sock"
        );

        // Install independent restoration guards immediately before any later
        // fallible step (`tempdir`, `losetup`, `mkfs.btrfs`, `mount`).
        let state_guard = PathBackupGuard::capture(PathBuf::from(DEFAULT_STATE_DIR))
            .expect("capture /var/lib/ws-ckpt restoration guard");
        let config_path = PathBuf::from(CONFIG_FILE_PATH);
        let config_dir = config_path
            .parent()
            .expect("CONFIG_FILE_PATH must have a parent directory");
        let config_guard = if config_dir.exists() {
            PathBackupGuard::capture(config_path.clone())
        } else {
            PathBackupGuard::capture(config_dir.to_path_buf())
        }
        .expect("capture /etc/ws-ckpt restoration guard");

        let tempdir = tempfile::tempdir().expect("create isolated test dir");
        let img_path = tempdir.path().join("btrfs.img");
        let mount_path = tempdir.path().join("mnt");
        let socket_path = tempdir.path().join("ws-ckpt.sock");

        let mount = LoopBtrfsMount::create(&img_path, mount_path);

        // Pin backend explicitly to the fixture's Btrfs mount so the production
        // CLI never falls back to BtrfsLoop or an unrelated host config.
        std::fs::create_dir_all(config_dir).expect("create isolated config dir");
        std::fs::write(
            &config_path,
            render_pinned_btrfs_base_config(&mount.mount_path),
        )
        .expect("write pinned btrfs-base config.toml");

        Self {
            mount,
            _state_guard: state_guard,
            _config_guard: config_guard,
            socket_path,
            _tempdir: tempdir,
        }
    }

    fn spawn_daemon(&self, deny_seccomp: bool) -> Child {
        let mut cmd = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"));
        cmd.args([
            "daemon",
            "--mount-path",
            self.mount.mount_path.to_str().unwrap(),
            "--socket",
            self.socket_path.to_str().unwrap(),
        ])
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());

        if deny_seccomp {
            let filter = deny_seccomp_install_filter();
            // SAFETY: only calls async-signal-safe `prctl(2)` with a stack-copied
            // BPF array before `exec` of the production `ws-ckpt` binary.
            unsafe {
                cmd.pre_exec(move || install_deny_seccomp_filter(&filter));
            }
        }

        cmd.spawn().expect("spawn ws-ckpt daemon")
    }
}

fn wait_for_exit(child: &mut Child, timeout: Duration) -> Option<std::process::ExitStatus> {
    let deadline = Instant::now() + timeout;
    loop {
        if let Some(status) = child.try_wait().expect("poll child status") {
            return Some(status);
        }
        if Instant::now() >= deadline {
            return None;
        }
        std::thread::sleep(Duration::from_millis(25));
    }
}

#[test]
fn deny_seccomp_bpf_filter_structure_is_valid() {
    let filter = deny_seccomp_install_filter();
    assert_eq!(filter.len(), 9);
    assert_eq!(filter[1].k, libc::SYS_seccomp as u32);
    assert_eq!(filter[2].k, libc::SYS_prctl as u32);
    assert_eq!(filter[4].k, libc::PR_SET_SECCOMP as u32);
    assert_eq!(filter[7].k, SECCOMP_RET_ERRNO | (libc::EPERM as u32));
    assert_eq!(filter[8].k, SECCOMP_RET_ALLOW);
}

#[test]
fn pinned_btrfs_base_config_parses_with_production_loader() {
    let dir = tempfile::tempdir().expect("create temp dir");
    let config_path = dir.path().join("config.toml");
    let mount_path = dir.path().join("mnt");
    std::fs::write(&config_path, render_pinned_btrfs_base_config(&mount_path)).unwrap();

    let cfg = ws_ckpt_common::load_config_file(&config_path).expect("load pinned config.toml");
    assert_eq!(cfg.backend.r#type, "btrfs-base");
    assert_eq!(
        cfg.backend
            .btrfs_base
            .as_ref()
            .and_then(|b| b.btrfs_mount.as_ref()),
        Some(&mount_path)
    );
}

#[test]
fn path_backup_guard_restores_original_when_later_setup_panics() {
    let dir = tempfile::tempdir().expect("create temp dir");
    let state_dir = dir.path().join("state");
    std::fs::create_dir(&state_dir).unwrap();
    let sentinel = state_dir.join("sentinel.json");
    std::fs::write(&sentinel, r#"{"keep": true}"#).unwrap();

    let panic_res = std::panic::catch_unwind(|| {
        let _guard = PathBackupGuard::capture(state_dir.clone()).expect("capture state guard");
        assert!(!state_dir.exists());
        // Simulate a failure during later setup (e.g., invalid TMPDIR or mkfs).
        std::fs::create_dir(&state_dir).unwrap();
        std::fs::write(state_dir.join("partial.tmp"), "incomplete").unwrap();
        panic!("simulated later fixture setup failure");
    });
    assert!(panic_res.is_err());
    assert_eq!(
        std::fs::read_to_string(&sentinel).expect("sentinel must be restored"),
        r#"{"keep": true}"#
    );
    assert!(!state_dir.join("partial.tmp").exists());
}

#[test]
fn path_backup_guard_preserves_backup_when_restore_fails() {
    let dir = tempfile::tempdir().expect("create temp dir");
    let state_dir = dir.path().join("state");
    std::fs::create_dir(&state_dir).unwrap();
    std::fs::write(state_dir.join("sentinel.json"), r#"{"keep": true}"#).unwrap();

    let mut guard = PathBackupGuard::capture(state_dir.clone()).expect("capture state guard");
    let backup_path = guard
        .backup_path()
        .expect("backup path should exist")
        .to_path_buf();

    let err = guard
        .restore_with(|_src, _dst| Err(io::Error::new(io::ErrorKind::PermissionDenied, "denied")))
        .expect_err("simulated restore rename must fail");
    let kept_root = guard
        .preserve_on_restore_error(&err)
        .expect("backup root must be kept on restore error");

    // Prevent Drop from retrying restore after we explicitly preserved it.
    guard.backup = None;
    drop(guard);

    assert!(backup_path.exists(), "backup path must remain on disk");
    assert_eq!(
        std::fs::read_to_string(backup_path.join("sentinel.json")).unwrap(),
        r#"{"keep": true}"#
    );
    // Clean up our test-kept backup directory.
    std::fs::remove_dir_all(kept_root).unwrap();
}

#[test]
fn non_root_daemon_startup_exits_with_status_one_and_no_socket() {
    if unsafe { libc::geteuid() } == 0 {
        return;
    }
    let dir = tempfile::tempdir().expect("create temp dir");
    let socket = dir.path().join("ws-ckpt.sock");
    let output = Command::new(env!("CARGO_BIN_EXE_ws-ckpt"))
        .args([
            "daemon",
            "--mount-path",
            dir.path().to_str().unwrap(),
            "--socket",
            socket.to_str().unwrap(),
        ])
        .output()
        .expect("run ws-ckpt daemon as non-root");
    assert_eq!(output.status.code(), Some(1), "{output:?}");
    assert!(
        String::from_utf8_lossy(&output.stderr).contains("ws-ckpt daemon failed to start:"),
        "stderr={}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert!(!socket.exists());
    assert!(UnixStream::connect(&socket).is_err());
}

#[test]
#[ignore = "requires root + btrfs-progs + a free loop device"]
fn daemon_subprocess_fails_closed_on_seccomp_error_and_starts_normally_without_injection() {
    let fixture = PrivilegedDaemonFixture::new();
    let lockfile = Path::new(DEFAULT_STATE_DIR).join(LOCKFILE_NAME);

    // 1. Failure injection: kernel denies SYS_seccomp with EPERM via pre_exec.
    let mut denied = fixture.spawn_daemon(true);
    let status = wait_for_exit(&mut denied, Duration::from_secs(15)).unwrap_or_else(|| {
        let _ = unsafe { libc::kill(denied.id() as libc::pid_t, libc::SIGKILL) };
        let _ = denied.wait();
        panic!("ws-ckpt daemon kept running after kernel denied seccomp filter installation");
    });
    let output = denied
        .wait_with_output()
        .expect("collect denied daemon output");
    let stderr = String::from_utf8_lossy(&output.stderr);

    assert_eq!(
        status.code(),
        Some(1),
        "expected exit status 1 on seccomp install failure, stderr={stderr}"
    );
    assert!(
        stderr.contains("Failed to apply seccomp filter"),
        "expected seccomp failure context on stderr, got: {stderr}"
    );
    assert!(
        !fixture.socket_path.exists(),
        "listener socket {:?} must not exist when seccomp installation fails",
        fixture.socket_path
    );
    assert!(
        UnixStream::connect(&fixture.socket_path).is_err(),
        "listener socket must never become ready on seccomp installation failure"
    );
    assert!(
        !lockfile.exists(),
        "startup lockfile {:?} must be cleaned up on fail-closed exit",
        lockfile
    );

    // 2. Control run: same binary and fixture without seccomp denial must
    //    bind its socket, stay alive, and exit cleanly on SIGTERM.
    let mut control = fixture.spawn_daemon(false);
    let deadline = Instant::now() + Duration::from_secs(15);
    let connected = loop {
        if let Ok(stream) = UnixStream::connect(&fixture.socket_path) {
            break Some(stream);
        }
        if let Some(early) = control.try_wait().expect("poll control daemon") {
            let output = control.wait_with_output().expect("collect control output");
            panic!(
                "control ws-ckpt daemon exited early ({early:?}): stdout={} stderr={}",
                String::from_utf8_lossy(&output.stdout),
                String::from_utf8_lossy(&output.stderr)
            );
        }
        if Instant::now() >= deadline {
            break None;
        }
        std::thread::sleep(Duration::from_millis(50));
    };

    if connected.is_none() {
        let _ = unsafe { libc::kill(control.id() as libc::pid_t, libc::SIGKILL) };
        let output = control.wait_with_output().expect("collect control output");
        panic!(
            "control ws-ckpt daemon socket {:?} never became ready: stderr={}",
            fixture.socket_path,
            String::from_utf8_lossy(&output.stderr)
        );
    }
    drop(connected);

    assert!(
        control.try_wait().expect("poll running daemon").is_none(),
        "control daemon should remain running until SIGTERM"
    );
    let kill_rc = unsafe { libc::kill(control.id() as libc::pid_t, libc::SIGTERM) };
    assert_eq!(kill_rc, 0, "failed to send SIGTERM to control daemon");

    let control_status =
        wait_for_exit(&mut control, Duration::from_secs(15)).unwrap_or_else(|| {
            let _ = unsafe { libc::kill(control.id() as libc::pid_t, libc::SIGKILL) };
            let _ = control.wait();
            panic!("control ws-ckpt daemon did not exit after SIGTERM");
        });
    assert!(
        control_status.success(),
        "control ws-ckpt daemon should exit cleanly on SIGTERM, got {control_status:?}"
    );
    assert!(!fixture.socket_path.exists());
    assert!(!lockfile.exists());
}
