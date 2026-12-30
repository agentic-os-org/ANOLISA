//! Configuration publication must leave service-owned state entries available.

use serde_json::Value;
use std::{
    fs, io,
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd},
        unix::{
            ffi::OsStrExt,
            fs::{DirBuilderExt, MetadataExt, PermissionsExt},
        },
    },
    path::Path,
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

fn fixture() -> tempfile::TempDir {
    // Keep the service sockets short even in a deeply nested checkout.
    let root = tempfile::tempdir_in("/tmp").unwrap();
    fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
    fs::DirBuilder::new()
        .mode(0o700)
        .create(root.path().join("state"))
        .unwrap();
    let qoder = root.path().join("qoder");
    let fixture = Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/launcher/qoder.py");
    fs::copy(fixture, &qoder).unwrap();
    fs::set_permissions(qoder, fs::Permissions::from_mode(0o700)).unwrap();
    root
}

fn isolated_aw(root: &Path) -> Command {
    let mut command = super::aw();
    command
        .current_dir(root)
        .env_clear()
        .env("PATH", std::env::var_os("PATH").unwrap_or_default())
        .env("HOME", root)
        .env("XDG_RUNTIME_DIR", root)
        .env("FAKE_ROOT", root);
    command
}

fn init(root: &Path, config: &Path, short: bool) -> Command {
    let mut command = isolated_aw(root);
    command
        .args(["config", "init", "--prefix"])
        .arg(root.join("prefix"))
        .arg("--state-dir")
        .arg(root.join("state"))
        .arg("--config")
        .arg(config)
        .arg("--qoder")
        .arg(root.join("qoder"));
    if short {
        command.arg("--short");
    }
    command
}

#[test]
fn reserved_paths_fail_before_publishing_configuration_or_binding() {
    for name in [
        "service.log",
        "./service.log",
        "service.log/aw.yaml",
        "journal",
        "./journal",
        "journal/aw.yaml",
        "journal//./aw.yaml",
        "aw.sock",
        "io.sock",
        ".aw.tmp",
        ".io.tmp",
        "service.lock",
        "launch.lock",
        &format!("config-{}.yaml", "0123456789abcdef".repeat(4)),
    ] {
        for short in [false, true] {
            for json in [false, true] {
                let root = fixture();
                let state = root.path().join("state");
                let config = state.join(name);
                let parent = config.parent().unwrap();
                if parent != state {
                    fs::DirBuilder::new().mode(0o700).create(parent).unwrap();
                }
                let mut command = init(root.path(), &config, short);
                if json {
                    command.arg("--json");
                }
                let output = command.output().unwrap();
                assert_eq!(
                    output.status.code(),
                    Some(1),
                    "{name}, short={short}, json={json}: {output:?}"
                );
                if json {
                    assert!(output.stderr.is_empty());
                    let body: Value = serde_json::from_slice(&output.stdout).unwrap();
                    assert_eq!(body["status"], "failed");
                    assert_eq!(body["error"]["code"], "package_contract");
                } else {
                    assert!(output.stdout.is_empty());
                    let error = String::from_utf8(output.stderr).unwrap();
                    assert!(error.contains("reserved for the AW service"), "{error}");
                }
                if parent != state {
                    // Removing the pre-existing directory also verifies that it is empty.
                    fs::remove_dir(parent).unwrap();
                }
                assert_eq!(fs::read_dir(&state).unwrap().count(), 0, "{name}");
            }
        }
    }
}

#[test]
fn user_filenames_and_service_names_outside_state_remain_available() {
    for short in [false, true] {
        for name in [
            "state/aw.yaml",
            "state/config-prod.yaml",
            "state/native-policy.yaml",
            "state/launch-policy.yaml",
            "service.log",
            "journal",
        ] {
            let root = fixture();
            let config = root.path().join(name);
            let output = init(root.path(), &config, short).output().unwrap();
            assert!(output.status.success(), "{name}: {output:?}");
            assert!(config.is_file());
            assert_eq!(aw_config::default_binding(&config).is_file(), short);
        }
    }
}

const TIMEOUT: Duration = Duration::from_secs(10);

fn run_bounded(command: &mut Command, timeout: Duration) -> io::Result<()> {
    let deadline = Instant::now() + timeout;
    let mut child = command.stdin(Stdio::null()).stdout(Stdio::null()).spawn()?;
    loop {
        match child.try_wait() {
            Ok(Some(status)) if status.success() => return Ok(()),
            Ok(Some(status)) => return Err(io::Error::other(format!("aw exited with {status}"))),
            Ok(None) if Instant::now() < deadline => thread::sleep(Duration::from_millis(10)),
            result => {
                child.kill()?;
                child.wait()?;
                return Err(result
                    .err()
                    .unwrap_or_else(|| io::ErrorKind::TimedOut.into()));
            }
        }
    }
}

// The on-demand service starts a new session and survives a killed launcher.
fn terminate_service(state: &Path) -> io::Result<()> {
    let aw = fs::metadata(env!("CARGO_BIN_EXE_aw"))?;
    for entry in fs::read_dir("/proc")?.flatten() {
        let Ok(pid) = entry.file_name().to_string_lossy().parse::<i32>() else {
            continue;
        };
        let process = entry.path();
        if fs::read_link(process.join("cwd")).ok().as_deref() != Some(state) {
            continue;
        }
        // Pin the PID before checking the service command so reuse cannot redirect a signal.
        // SAFETY: pidfd_open takes a numeric PID and zero flags.
        let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
        if fd < 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() == Some(libc::ESRCH) {
                continue;
            }
            return Err(error);
        }
        // SAFETY: a successful pidfd_open returns a new owned descriptor.
        let fd = unsafe { OwnedFd::from_raw_fd(fd as i32) };
        let Ok(command) = fs::read(process.join("cmdline")) else {
            continue;
        };
        let args: Vec<_> = command.split(|byte| *byte == 0).collect();
        // Only the on-demand service belongs to this fixture.
        let [_, b"service", b"serve", b"--config", _, b"--state-dir", dir, b"--detach-on-ready", b""] =
            args.as_slice()
        else {
            continue;
        };
        let Ok(exe) = fs::metadata(process.join("exe")) else {
            continue;
        };
        if *dir != state.as_os_str().as_bytes() || (exe.dev(), exe.ino()) != (aw.dev(), aw.ino()) {
            continue;
        }
        let mut poll = libc::pollfd {
            fd: fd.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        for signal in [libc::SIGTERM, libc::SIGKILL] {
            // SAFETY: the live pidfd identifies only the verified service. No siginfo is supplied.
            let sent = unsafe {
                libc::syscall(
                    libc::SYS_pidfd_send_signal,
                    fd.as_raw_fd(),
                    signal,
                    std::ptr::null::<libc::siginfo_t>(),
                    0,
                )
            };
            if sent < 0 {
                let error = io::Error::last_os_error();
                if error.raw_os_error() != Some(libc::ESRCH) {
                    return Err(error);
                }
            }
            // SAFETY: poll has one writable entry and the descriptor remains open.
            if unsafe { libc::poll(&mut poll, 1, 2000) } > 0 && poll.revents & libc::POLLIN != 0 {
                return Ok(());
            }
        }
        return Err(io::ErrorKind::TimedOut.into());
    }
    Ok(())
}

struct ServiceGuard<'a> {
    root: &'a Path,
    stop: Option<Command>,
}

impl<'a> ServiceGuard<'a> {
    fn launch(root: &'a Path, config: &Path) -> Self {
        // Stop by socket even if a regression makes the configuration unreadable.
        let mut stop = isolated_aw(root);
        stop.args(["service", "stop", "--socket"])
            .arg(root.join("state/aw.sock"));
        let guard = Self {
            root,
            stop: Some(stop),
        };
        run_bounded(
            isolated_aw(root)
                .args(["run", "--config"])
                .arg(config)
                .args(["--agent", "qoder", "--", "--scenario", "no-hooks"]),
            TIMEOUT,
        )
        .unwrap();
        guard
    }

    fn stop(&mut self) -> io::Result<()> {
        let Some(mut stop) = self.stop.take() else {
            return Ok(());
        };
        let state = self.root.join("state");
        let socket = state.join("aw.sock");
        if let Err(error) = run_bounded(&mut stop, Duration::from_secs(5)) {
            terminate_service(&state)?;
            return Err(error);
        }
        let deadline = Instant::now() + Duration::from_secs(5);
        while socket.exists() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(10));
        }
        if socket.exists() {
            terminate_service(&state)?;
            return Err(io::ErrorKind::TimedOut.into());
        }
        Ok(())
    }
}

impl Drop for ServiceGuard<'_> {
    fn drop(&mut self) {
        if let Err(error) = self.stop() {
            eprintln!("on-demand service cleanup: {error}");
        }
    }
}

#[test]
fn bounded_wait_kills_and_reaps_a_stalled_child() {
    let mut command = Command::new("/bin/sleep");
    command.arg("60");
    let error = run_bounded(&mut command, Duration::from_millis(50)).unwrap_err();
    assert_eq!(error.kind(), io::ErrorKind::TimedOut);
}

#[test]
fn drop_terminates_the_detached_service_if_stop_cannot_start() {
    let root = fixture();
    let config = root.path().join("state/settings.yaml");
    assert!(init(root.path(), &config, false)
        .output()
        .unwrap()
        .status
        .success());
    let mut guard = ServiceGuard::launch(root.path(), &config);
    let socket = root.path().join("state/aw.sock");
    let (_, status) =
        aw_service::Client::connect_with_status(&socket, Instant::now() + TIMEOUT).unwrap();
    let pid = u32::try_from(status["pid"].as_u64().unwrap()).unwrap();
    let service = aw_service::ProcessIdentity::read(pid).unwrap();
    guard.stop = Some(Command::new(root.path().join("missing-aw")));
    drop(guard);
    assert!(service.check().is_err());
    assert!(!socket.exists());
}

#[test]
fn on_demand_service_preserves_settings_in_state() {
    for short in [false, true] {
        let root = fixture();
        let state = root.path().join("state");
        let config = state.join("settings.yaml");
        let output = init(root.path(), &config, short).output().unwrap();
        assert!(output.status.success(), "{output:?}");
        let original = fs::read(&config).unwrap();
        let binding = aw_config::default_binding(&config);
        let original_binding = short.then(|| fs::read(&binding).unwrap());
        let log = state.join("service.log");
        assert!(!log.exists());

        let mut guard = ServiceGuard::launch(root.path(), &config);
        guard.stop().unwrap();
        assert!(log.metadata().unwrap().len() > 0);
        assert_eq!(fs::read(&config).unwrap(), original);
        if let Some(bytes) = original_binding {
            assert_eq!(fs::read(binding).unwrap(), bytes);
        }
        let validate = isolated_aw(root.path())
            .args(["config", "validate", "--config"])
            .arg(&config)
            .output()
            .unwrap();
        assert!(validate.status.success(), "{validate:?}");
    }
}
