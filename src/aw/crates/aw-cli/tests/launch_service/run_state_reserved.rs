//! Launch must preserve configuration and deployment files in service-owned locations.

use aw_service::{launch_service::config_revision, Client, Operation};
use std::{
    ffi::OsStr,
    fs,
    os::{
        fd::{AsRawFd, FromRawFd, OwnedFd},
        unix::{
            ffi::OsStrExt,
            fs::{symlink, FileTypeExt, MetadataExt, PermissionsExt},
        },
    },
    path::{Path, PathBuf},
    process::{Command, Output},
    time::{Duration, Instant},
};

use super::AW;

struct Fixture {
    root: tempfile::TempDir,
    state: PathBuf,
    config: PathBuf,
}

fn success(command: &mut Command) -> Output {
    let output = command.output().unwrap();
    assert!(output.status.success(), "{command:?}: {output:?}");
    output
}

fn mode(path: &Path, bits: u32) {
    fs::set_permissions(path, fs::Permissions::from_mode(bits)).unwrap();
}

impl Fixture {
    fn new(short: bool, name: &str) -> Self {
        let root = tempfile::tempdir_in("/tmp").unwrap();
        let state = root.path().join("state");
        let config = root.path().join(name);
        let f = Self {
            root,
            state,
            config,
        };
        mode(f.root.path(), 0o700);
        for directory in ["state", "work", "bin", ".qoder"] {
            fs::create_dir(f.path(directory)).unwrap();
            mode(&f.path(directory), 0o700);
        }
        let qoder = f.path("bin/qoder");
        fs::copy(
            Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/launcher/qoder.py"),
            &qoder,
        )
        .unwrap();
        mode(&qoder, 0o700);
        let mut init = f.command();
        init.args(["config", "init", "--prefix"])
            .arg(f.path("prefix"))
            .arg("--state-dir")
            .arg(&f.state)
            .arg("--config")
            .arg(&f.config)
            .arg("--qoder")
            .arg(qoder);
        if short {
            init.arg("--short");
        }
        success(&mut init);
        f
    }

    fn path(&self, name: &str) -> PathBuf {
        self.root.path().join(name)
    }

    fn command(&self) -> Command {
        // Bound foreground serve even if the check regresses.
        let mut command = Command::new("timeout");
        command
            .args(["-k", "2", "12", AW])
            .current_dir(self.path("work"))
            .env("HOME", self.root.path())
            .env("XDG_RUNTIME_DIR", self.root.path())
            .env("FAKE_ROOT", self.root.path());
        command
    }

    fn copy(&self, name: &str) -> PathBuf {
        let path = self.state.join(name);
        fs::create_dir_all(path.parent().unwrap()).unwrap();
        fs::copy(&self.config, &path).unwrap();
        mode(&path, 0o600);
        path
    }

    fn launch(&self, action: &str, config: &Path, binding: Option<&Path>) -> Command {
        let mut command = self.command();
        command
            .args(action.split_whitespace())
            .arg("--config")
            .arg(config);
        if let Some(path) = binding {
            command.arg("--binding").arg(path);
        }
        match action {
            "run" => {
                command.args(["--agent", "qoder", "--", "--scenario", "no-hooks"]);
            }
            "service serve" => {
                command.arg("--state-dir").arg(&self.state);
            }
            "instance exec" | "instance setup" => {
                command
                    .args(["--agent", "qoder", "--directory"])
                    .arg(self.path("startup"));
            }
            "connect" | "instance prepare" => {
                command.args(["--agent", "qoder"]);
            }
            "config validate" => {}
            _ => panic!("unexpected action"),
        }
        command
    }

    fn reject(&self, command: &mut Command, input: &Path) {
        self.reject_with(command, input, "reserved service state path");
    }

    fn reject_with(&self, command: &mut Command, input: &Path, message: &str) {
        self.reject_preserving_input(command, input, message);
        assert!(!self.path("started-one").exists());
        assert!(!self.path("startup").exists());
        assert!(!self.path(".qoder/settings.json").exists());
        assert!(!self.path("aw/connections").exists());
    }

    fn reject_preserving_input(&self, command: &mut Command, input: &Path, message: &str) {
        let original = fs::read(input).unwrap();
        let link = fs::read_link(input).ok();
        let inode = fs::symlink_metadata(input).unwrap().ino();
        let before = self.entries();
        let output = command.output().unwrap();
        assert_eq!(output.status.code(), Some(1), "{command:?}: {output:?}");
        assert!(
            String::from_utf8_lossy(&output.stderr).contains(message),
            "{command:?}: {output:?}"
        );
        assert_eq!(fs::read(input).unwrap(), original);
        assert_eq!(fs::read_link(input).ok(), link);
        assert_eq!(fs::symlink_metadata(input).unwrap().ino(), inode);
        assert_eq!(self.entries(), before, "{command:?}");
    }

    fn entries(&self) -> Vec<PathBuf> {
        let mut paths: Vec<_> = fs::read_dir(&self.state)
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .collect();
        paths.sort();
        paths
    }

    fn reject_all(&self, config: &Path, binding: Option<&Path>) {
        let input = binding.unwrap_or(config);
        for action in [
            "run",
            "service serve",
            "connect",
            "instance setup",
            "instance prepare",
            "instance exec",
        ] {
            self.reject(&mut self.launch(action, config, binding), input);
        }
        let pid = std::process::id().to_string();
        self.reject(
            self.launch("connect", config, binding)
                .args(["--pid", &pid]),
            input,
        );
        let mut sdk = self.command();
        sdk.args(["connect", "--sdk-pid", &pid, "--config"])
            .arg(config);
        if let Some(path) = binding {
            sdk.arg("--binding").arg(path);
        }
        self.reject(&mut sdk, input);
    }

    fn stop(&self, daemon: &OwnedFd, runtime: &Path) {
        success(
            self.command()
                .env("XDG_RUNTIME_DIR", runtime)
                .args(["service", "stop", "--config"])
                .arg(&self.config),
        );
        assert!(exited(daemon));
        assert!(!self.state.join("aw.sock").exists());
    }

    // Pin the PID before checking the executable and the private fixture directory.
    // This also covers a daemon that started just before a failed assertion.
    fn daemons(&self) -> Vec<OwnedFd> {
        let (Ok(binary), Ok(entries)) = (fs::metadata(AW), fs::read_dir("/proc")) else {
            return Vec::new();
        };
        let mut found = Vec::new();
        for entry in entries.flatten() {
            let Ok(pid) = entry.file_name().to_string_lossy().parse::<u32>() else {
                continue;
            };
            let exe = entry.path().join("exe");
            let matches_binary = || {
                fs::metadata(&exe)
                    .is_ok_and(|info| (info.dev(), info.ino()) == (binary.dev(), binary.ino()))
            };
            if !matches_binary() {
                continue;
            }
            // SAFETY: pidfd_open takes a PID and zero flags.
            let fd = unsafe { libc::syscall(libc::SYS_pidfd_open, pid, 0) };
            if fd < 0 {
                continue;
            }
            // SAFETY: pidfd_open returned a new owned descriptor.
            let fd = unsafe { OwnedFd::from_raw_fd(fd as i32) };
            let Ok(cmd) = fs::read(entry.path().join("cmdline")) else {
                continue;
            };
            let args: Vec<_> = cmd
                .split(|byte| *byte == 0)
                .map(OsStr::from_bytes)
                .collect();
            if matches_binary()
                && args.len() >= 7
                && args[1] == "service"
                && args[2] == "serve"
                && args[5] == "--state-dir"
                && Path::new(args[6]).starts_with(self.root.path())
            {
                found.push(fd);
            }
        }
        found
    }
}

fn exited(fd: &OwnedFd) -> bool {
    let mut poll = libc::pollfd {
        fd: fd.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    // SAFETY: poll receives one live descriptor and a bounded timeout.
    unsafe { libc::poll(&mut poll, 1, 3000) == 1 && poll.revents & libc::POLLIN != 0 }
}

fn fixture_sockets(dir: &Path, depth: usize, sockets: &mut Vec<PathBuf>) {
    let Ok(entries) = fs::read_dir(dir) else {
        return;
    };
    for entry in entries.flatten() {
        let Ok(kind) = entry.file_type() else {
            continue;
        };
        if kind.is_dir() && depth > 0 {
            fixture_sockets(&entry.path(), depth - 1, sockets);
        } else if kind.is_socket() && entry.file_name() == "aw.sock" {
            sockets.push(entry.path());
        }
    }
}

impl Drop for Fixture {
    fn drop(&mut self) {
        // Stop even when /proc or pidfd_open is unavailable. The deepest fixture
        // state is real/runtime/aw/<revision>. Never follow a directory symlink.
        let mut sockets = Vec::new();
        fixture_sockets(self.root.path(), 4, &mut sockets);
        let deadline = Instant::now() + Duration::from_secs(2);
        for socket in &sockets {
            let _ =
                Client::connect(socket, deadline).and_then(|c| c.call(Operation::Stop, deadline));
        }
        while Instant::now() < deadline && sockets.iter().any(|s| s.exists()) {
            std::thread::sleep(Duration::from_millis(10));
        }
        let daemons = self.daemons();
        for fd in &daemons {
            for signal in [libc::SIGTERM, libc::SIGKILL] {
                let info = std::ptr::null::<libc::siginfo_t>();
                // SAFETY: the pidfd pins the verified daemon, with no siginfo or flags.
                unsafe {
                    libc::syscall(libc::SYS_pidfd_send_signal, fd.as_raw_fd(), signal, info, 0);
                }
                if exited(fd) {
                    break;
                }
            }
        }
        for socket in sockets.iter().filter(|s| s.exists()) {
            eprintln!("fixture service shutdown unconfirmed at {socket:?}");
        }
        if !std::thread::panicking() {
            assert!(daemons.is_empty(), "unexpected detached service");
            assert!(
                sockets.is_empty(),
                "unexpected service sockets: {sockets:?}"
            );
        }
    }
}

#[test]
fn log_remains_valid_after_absolute_relative_and_aliased_launches() {
    for short in [false, true] {
        let f = Fixture::new(short, if short { "service.log" } else { "home.yaml" });
        let log = f.copy("service.log");
        symlink(&f.state, f.path("s")).unwrap();
        symlink(&log, f.path("my.yaml")).unwrap();
        let binding = short.then(|| aw_config::default_binding(&f.config));
        if let Some(source) = &binding {
            fs::copy(source, aw_config::default_binding(&log)).unwrap();
        }
        for path in [
            &log,
            Path::new("../state/service.log"),
            &f.path("s/./service.log"),
        ] {
            success(&mut f.launch("config validate", &log, None));
            f.reject(&mut f.launch("run", path, None), &log);
            success(&mut f.launch("config validate", &log, None));
            assert!(!f.state.join("aw.sock").exists());
        }
        f.reject(
            &mut f.launch("run", &f.path("my.yaml"), binding.as_deref()),
            &log,
        );
        f.reject(
            f.launch("run", Path::new("/dev/stdin"), binding.as_deref())
                .stdin(fs::File::open(&log).unwrap()),
            &log,
        );
    }
}

#[test]
fn all_launch_modes_preserve_service_entries_and_staged_symlinks() {
    let f = Fixture::new(false, "home.yaml");
    for name in [
        "service.log",
        ".aw.tmp",
        ".io.tmp",
        "aw.sock",
        "io.sock",
        "launch.lock",
        "service.lock",
        "journal",
        "journal/aw.yaml",
        &format!("config-{}.yaml", "a".repeat(64)),
    ] {
        let path = f.copy(name);
        f.reject_all(&path, None);
        fs::remove_file(path).unwrap();
    }
    let staged = f.state.join(".aw.tmp");
    symlink(&f.config, &staged).unwrap();
    f.reject_all(&staged, None);
}

#[test]
fn deployment_binding_cannot_occupy_a_runtime_entry() {
    let f = Fixture::new(true, "home.yaml");
    let binding = aw_config::default_binding(&f.config);
    for name in ["service.log", ".aw.tmp", ".io.tmp"] {
        let path = f.state.join(name);
        fs::copy(&binding, &path).unwrap();
        f.reject_all(&f.config, Some(&path));
    }
    let path = f.state.join("service.log");
    fs::remove_file(&binding).unwrap();
    symlink(&path, &binding).unwrap();
    f.reject(&mut f.launch("run", &f.config, None), &path);
    f.reject(&mut f.launch("service serve", &f.config, None), &path);
}

#[test]
fn only_serve_accepts_the_exact_private_launcher_snapshot() {
    let f = Fixture::new(false, "home.yaml");
    let revision = config_revision(&fs::read(&f.config).unwrap());
    let path = f.copy(&format!("config-{revision}.yaml"));
    f.reject(&mut f.launch("service serve", &path, None), &path);
    mode(&path, 0o400);
    symlink(&f.state, f.path("state-alias")).unwrap();
    let alias = f.path("state-alias").join(path.file_name().unwrap());
    f.reject(&mut f.launch("service serve", &alias, None), &path);
    f.reject(&mut f.launch("run", &path, None), &path);
    f.reject_with(
        &mut f.launch("service serve", &path, Some(&f.config)),
        &path,
        "--binding requires an aw/v1alpha2 short policy",
    );
    fs::hard_link(&path, f.path("copy")).unwrap();
    f.reject(&mut f.launch("service serve", &path, None), &path);
    fs::remove_file(f.path("copy")).unwrap();
    symlink(&path, f.path("alias")).unwrap();
    f.reject(
        &mut f.launch("service serve", &f.path("alias"), None),
        &path,
    );
    fs::remove_file(&path).unwrap();
    mode(&f.config, 0o400);
    symlink(&f.config, &path).unwrap();
    f.reject(&mut f.launch("service serve", &path, None), &path);
    let wrong = f.copy(&format!("config-{}.yaml", "0".repeat(64)));
    mode(&wrong, 0o400);
    f.reject(&mut f.launch("service serve", &wrong, None), &wrong);
}

#[test]
fn ordinary_files_allow_on_demand_launch_and_clean_shutdown() {
    for short in [false, true] {
        for name in ["home.yaml", "state/settings.yaml", "service.log"] {
            let f = Fixture::new(short, name);
            let config = fs::read(&f.config).unwrap();
            let binding = aw_config::default_binding(&f.config);
            let deployment = short.then(|| fs::read(&binding).unwrap());
            success(&mut f.launch("run", &f.config, None));
            let daemons = f.daemons();
            assert_eq!(daemons.len(), 1);
            assert!(f.path("started-one").exists());
            assert!(fs::metadata(f.state.join("service.log")).unwrap().len() > 0);
            let snapshot = f
                .entries()
                .into_iter()
                .find(|path| path.file_name().unwrap().as_bytes().starts_with(b"config-"))
                .unwrap();
            assert_eq!(fs::metadata(&snapshot).unwrap().mode() & 0o7777, 0o400);
            assert_eq!(
                snapshot,
                f.state.join(format!(
                    "config-{}.yaml",
                    config_revision(&fs::read(&snapshot).unwrap())
                ))
            );
            f.stop(&daemons[0], f.root.path());
            assert_eq!(fs::read(&f.config).unwrap(), config);
            assert_eq!(fs::read(&binding).ok(), deployment);
        }
    }
}

fn daemon(f: &Fixture, state: &Path, endpoint: &Path) -> Vec<u8> {
    let mut value = aw_config::parse_value(&fs::read(&f.config).unwrap()).unwrap();
    value["spec"]["daemon"]["state_dir"] = serde_json::json!(state);
    value["spec"]["daemon"]["endpoint"] = serde_json::json!(endpoint);
    serde_json::to_vec(&value).unwrap()
}

#[test]
fn explicit_state_allows_a_shared_symlinked_ancestor() {
    check_snapshot_under_symlinked_ancestor(false);
}

#[test]
fn automatic_state_allows_a_shared_symlinked_ancestor() {
    check_snapshot_under_symlinked_ancestor(true);
}

fn check_snapshot_under_symlinked_ancestor(automatic: bool) {
    let mut f = Fixture::new(false, "home.yaml");
    fs::create_dir(f.path("real")).unwrap();
    symlink("real", f.path("alias")).unwrap();
    // The launcher requires the state directory and its parent to be real directories.
    let runtime = f.path("alias/runtime");
    fs::create_dir(&runtime).unwrap();
    mode(&runtime, 0o700);
    let auto = Path::new("auto");
    f.state = runtime.join("state");
    let bytes = daemon(&f, if automatic { auto } else { &f.state }, auto);
    let revision = config_revision(&bytes);
    if automatic {
        f.state = runtime.join("aw").join(&revision[..24]);
    }
    fs::write(&f.config, &bytes).unwrap();
    success(
        f.launch("run", &f.config, None)
            .env("XDG_RUNTIME_DIR", &runtime),
    );
    let daemons = f.daemons();
    assert_eq!(daemons.len(), 1);
    assert!(f.path("started-one").exists());
    let snapshot = f.state.join(format!("config-{revision}.yaml"));
    let meta = fs::symlink_metadata(&snapshot).unwrap();
    assert!(meta.is_file());
    assert_eq!(meta.mode() & 0o7777, 0o400);
    assert_eq!(fs::read(&snapshot).unwrap(), bytes);
    f.stop(&daemons[0], &runtime);

    let link = f.path("link.yaml");
    symlink(&snapshot, &link).unwrap();
    let mut serve = f.launch("service serve", &link, None);
    f.reject_preserving_input(&mut serve, &link, "reserved service state path");
}

#[test]
fn launch_resolves_automatic_state_and_existing_ancestors() {
    let f = Fixture::new(false, "home.yaml");
    let auto = Path::new("auto");
    let bytes = daemon(&f, auto, auto);
    let state = f.path("aw").join(&config_revision(&bytes)[..24]);
    fs::create_dir_all(&state).unwrap();
    let path = state.join("service.log");
    fs::write(&path, &bytes).unwrap();
    f.reject(&mut f.launch("run", &path, None), &path);

    symlink(f.root.path(), f.path("alias")).unwrap();
    let path = f.state.join(".io.tmp");
    fs::write(&path, daemon(&f, auto, &f.path("alias/state/aw.sock"))).unwrap();
    f.reject(&mut f.launch("run", &path, None), &path);

    for name in ["alias/home.yaml", "alias/home.yaml/missing/state"] {
        fs::write(&f.config, daemon(&f, &f.path(name), auto)).unwrap();
        f.reject(&mut f.launch("instance setup", &f.config, None), &f.config);
    }
}

#[test]
fn serve_uses_its_explicit_state_and_preserves_short_policies() {
    let f = Fixture::new(false, "home.yaml");
    let log = f.state.join("service.log");
    fs::write(&log, daemon(&f, Path::new("auto"), Path::new("auto"))).unwrap();
    f.reject(&mut f.launch("service serve", &log, None), &log);

    let f = Fixture::new(true, "home.yaml");
    let hash = config_revision(&fs::read(&f.config).unwrap());
    let snapshot = f.copy(&format!("config-{hash}.yaml"));
    mode(&snapshot, 0o400);
    let binding = aw_config::default_binding(&f.config);
    f.reject(
        &mut f.launch("service serve", &snapshot, Some(&binding)),
        &snapshot,
    );
}

#[test]
fn offline_setup_and_removal_do_not_require_a_usable_runtime() {
    let f = Fixture::new(false, "home.yaml");
    let path = f.state.join("service.log");
    let auto = Path::new("auto");
    fs::write(&path, daemon(&f, auto, auto)).unwrap();
    let runtime = f.path("runtime");
    fs::create_dir(&runtime).unwrap();
    mode(&runtime, 0o000);
    success(
        f.launch("instance setup", &path, None)
            .env("XDG_RUNTIME_DIR", &runtime),
    );
    mode(&runtime, 0o700);
    let descriptor = f.path("startup/aw-native-bootstrap.json");
    assert!(descriptor.exists());
    // The edited policy now selects the directory containing its own service.log.
    fs::copy(&f.config, &path).unwrap();
    success(f.launch("instance setup", &path, None).arg("--remove"));
    assert!(!descriptor.exists());
    assert_eq!(fs::read(path).unwrap(), fs::read(&f.config).unwrap());
}

#[test]
fn anonymous_stdin_reaches_agent_selection() {
    use std::{io::Write, process::Stdio};
    let f = Fixture::new(false, "home.yaml");
    let mut child = f
        .command()
        .args(["run", "--config", "/dev/stdin", "--agent", "missing"])
        .stdin(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    child
        .stdin
        .take()
        .unwrap()
        .write_all(&fs::read(&f.config).unwrap())
        .unwrap();
    let output = child.wait_with_output().unwrap();
    assert_eq!(output.status.code(), Some(1));
    let error = String::from_utf8_lossy(&output.stderr);
    assert!(
        error.contains("target") || error.contains("Agent"),
        "{error}"
    );
}

#[test]
fn safe_links_up_to_the_linux_limit_allow_launch() {
    let f = Fixture::new(false, "home.yaml");
    let mut path = f.config.clone();
    for i in 0..40 {
        let link = f.path(&format!("safe-{i}"));
        symlink(path.file_name().unwrap(), &link).unwrap();
        path = link;
    }
    success(&mut f.launch("run", &path, None));
    let daemons = f.daemons();
    assert_eq!(daemons.len(), 1);
    f.stop(&daemons[0], f.root.path());
    success(&mut f.launch("config validate", &path, None));
}

#[test]
fn intermediate_file_link_cannot_hide_a_reserved_entry() {
    let f = Fixture::new(false, "home.yaml");
    let link = f.path("link.yaml");
    let staged = f.state.join(".aw.tmp");
    symlink("work/../state/.aw.tmp", &link).unwrap();
    symlink("../home.yaml", &staged).unwrap();
    success(&mut f.launch("config validate", &link, None));
    f.reject_all(&link, None);
    assert_eq!(fs::read_link(&staged).unwrap(), Path::new("../home.yaml"));
    success(&mut f.launch("config validate", &link, None));
}

#[test]
fn intermediate_directory_link_cannot_hide_a_reserved_entry() {
    let f = Fixture::new(false, "home.yaml");
    let dir = f.path("dir");
    fs::create_dir(&dir).unwrap();
    fs::copy(&f.config, dir.join("home.yaml")).unwrap();
    let staged = f.state.join(".aw.tmp");
    symlink(&dir, &staged).unwrap();
    let path = staged.join("home.yaml");
    success(&mut f.launch("config validate", &path, None));
    f.reject_all(&path, None);
    assert_eq!(fs::read_link(&staged).unwrap(), dir);
    success(&mut f.launch("config validate", &path, None));
}

#[test]
fn intermediate_binding_link_is_protected_for_default_and_explicit_paths() {
    let f = Fixture::new(true, "home.yaml");
    let binding = aw_config::default_binding(&f.config);
    let real = f.path("real.deployment.json");
    let staged = f.state.join(".io.tmp");
    fs::rename(&binding, &real).unwrap();
    symlink(&staged, &binding).unwrap();
    symlink(&real, &staged).unwrap();
    for path in [None, Some(binding.as_path())] {
        success(&mut f.launch("config validate", &f.config, path));
        for action in ["run", "service serve"] {
            f.reject(&mut f.launch(action, &f.config, path), &binding);
        }
        assert_eq!(fs::read_link(&staged).unwrap(), real);
        success(&mut f.launch("config validate", &f.config, path));
    }
}

#[test]
fn looping_state_preserves_native_fallback_for_optional_profiles() {
    use serde_json::json;
    let f = Fixture::new(false, "home.yaml");
    fs::remove_dir(&f.state).unwrap();
    symlink("state", &f.state).unwrap();
    let mut document = aw_config::parse_value(&fs::read(&f.config).unwrap()).unwrap();
    let spec = &mut document["spec"];
    spec["agents"] = json!({"app": {
        "adapter": "sdk", "sdk": {"profiles": ["fixture.python"]},
        "argv": ["python3", "-c", "print('native'); raise SystemExit(42)"]
    }});
    spec["providers"] = json!({"policy": {
        "protocol": "aw-provider/v1alpha2", "timeout_ms": 1000,
        "max_output_bytes": 4096, "config": {},
        "transport": {"type": "stdio", "location": "agent", "argv": ["/bin/true"]}
    }});
    spec["events"] = json!({"tool.before": {
        "enabled": true, "required": false,
        "steps": [{"id": "policy", "provider": "policy", "operation": "check",
            "effects": ["observe"], "on_error": "report", "assurance": "best_effort"}]
    }});
    fs::write(&f.config, document.to_string()).unwrap();
    let output = f
        .command()
        .args(["instance", "exec", "--agent", "app", "--config"])
        .arg(&f.config)
        .arg("--directory")
        .arg(f.path("startup"))
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(42), "{output:?}");
    assert_eq!(output.stdout, b"native\n");
    assert_eq!(fs::read_link(&f.state).unwrap(), Path::new("state"));
}
