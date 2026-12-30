//! CLI discovery, application launch and service lifecycle.
#![cfg(target_os = "linux")]

#[path = "launch_service/agentsight.rs"]
mod agentsight;
#[path = "launch_service/audit_export.rs"]
mod audit_export;
#[path = "launch_service/bash_sandbox_examples.rs"]
mod bash_sandbox_examples;
#[path = "support/cli.rs"]
mod cli;
#[path = "launch_service/discovery.rs"]
mod discovery;
#[path = "launch_service/dispatch.rs"]
mod dispatch;
#[path = "launch_service/instance_exec_cli.rs"]
mod instance_exec_cli;
#[path = "launch_service/profile_launcher.rs"]
mod profile_launcher;
#[path = "launch_service/run_state_reserved.rs"]
mod run_state_reserved;
#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;

use aw_service::{
    launch_service::{ensure_service, EnsuredService},
    Client, Operation,
};
use cli::{aw, private_dir, AW};
use serde_json::json;
use std::{
    fs,
    os::unix::{
        fs::{DirBuilderExt, MetadataExt, PermissionsExt},
        net::UnixListener,
    },
    path::{Path, PathBuf},
    process::{Command, Stdio},
    sync::atomic::Ordering,
    thread,
    time::{Duration, Instant},
};

fn write_config(path: &Path, document: &serde_json::Value) {
    cli::write_private(path, serde_json::to_vec(document).unwrap());
}

const TIMEOUT: Duration = Duration::from_secs(10);
struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        // A deep checkout can exceed the Unix socket path limit.
        let directory = tempfile::Builder::new()
            .prefix("aw-launch-")
            .permissions(fs::Permissions::from_mode(0o700))
            .tempdir_in("/tmp")
            .unwrap();
        Self(directory.keep())
    }
    fn config(&self, startup: &str) -> Vec<u8> {
        serde_json::to_vec(&json!({"apiVersion":"aw/v1alpha1","kind":"AWConfiguration","metadata":{"name":"launch"},"spec":{
            "daemon":{"startup":startup,"endpoint":"auto","state_dir":self.0.join("state")},
            "execution":{"guarantee":"native_hook","default_event_budget_ms":1000},
            "audit":{"enabled":true,"payload":"metadata_only"},
            "agents":{"qoder":{"adapter":"qoder","argv":["qodercli"]}},"providers":{},"events":{}}})).unwrap()
    }
    fn register(&self, service: &EnsuredService) {
        fs::write(self.0.join("process.json"), json!({"pid":service.pid,"socket":service.paths.socket,
            "command":[AW,"service","serve","--config",service.paths.state_dir.join(format!("config-{}.yaml", service.paths.config_revision)),"--state-dir",service.paths.state_dir],
            "cwd":service.paths.state_dir,"log":service.paths.state_dir.join("service.log"),"ports":[],
            "expected_lifetime":"until this bounded test teardown", "stop":[AW,"service","stop","--socket",service.paths.socket]}).to_string()).unwrap();
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        if self.0.join("aw/connections").exists() {
            self.stop_sdk_services();
        }
        fs::remove_dir_all(&self.0).unwrap();
    }
}
struct Managed(EnsuredService);
impl Managed {
    fn start(fixture: &Fixture, bytes: &[u8]) -> Self {
        let service = Self(ensure_service(bytes, Path::new(AW), Instant::now() + TIMEOUT).unwrap());
        assert!(service.0.started);
        fixture.register(&service.0);
        service
    }
}
impl Drop for Managed {
    fn drop(&mut self) {
        let stopped = if self.0.paths.socket.exists() {
            self.0
                .client
                .call(Operation::Stop, Instant::now() + TIMEOUT)
                .map(|_| ())
        } else {
            Ok(())
        };
        let reaped = self.0.reap_started(Instant::now() + TIMEOUT);
        if thread::panicking() {
            if stopped.is_err() || reaped.is_err() {
                eprintln!("startup test teardown: {stopped:?}, {reaped:?}");
            }
        } else {
            stopped.unwrap();
            reaped.unwrap();
            assert!(!self.0.paths.socket.exists());
            assert!(!Path::new(&format!("/proc/{}", self.0.pid)).exists());
        }
    }
}

#[test]
fn starts_once_reuses_exact_revision_and_detaches_standard_streams() {
    let fixture = Fixture::new();
    let bytes = fixture.config("on_demand");
    let service = Managed::start(&fixture, &bytes);
    let reused =
        ensure_service(&bytes, Path::new("/not-needed"), Instant::now() + TIMEOUT).unwrap();
    assert!(!reused.started);
    assert_eq!(reused.pid, service.0.pid);
    assert_eq!(reused.client.identity(), service.0.client.identity());
    drop(reused);
    assert_eq!(
        service
            .0
            .client
            .call(Operation::Status, Instant::now() + TIMEOUT)
            .unwrap()["pid"],
        service.0.pid
    );
    for fd in [0, 1] {
        assert_eq!(
            fs::read_link(format!("/proc/{}/fd/{fd}", service.0.pid)).unwrap(),
            Path::new("/dev/null")
        );
    }
    assert_eq!(
        fs::read_link(format!("/proc/{}/fd/2", service.0.pid)).unwrap(),
        service.0.paths.state_dir.join("service.log")
    );
    let stat = fs::read_to_string(format!("/proc/{}/stat", service.0.pid)).unwrap();
    let fields: Vec<_> = stat
        .rsplit_once(')')
        .unwrap()
        .1
        .split_whitespace()
        .collect();
    assert_eq!(fields[3].parse::<u32>().unwrap(), service.0.pid);
    for entry in fs::read_dir(format!("/proc/{}/fd", service.0.pid)).unwrap() {
        if let Ok(path) = fs::read_link(entry.unwrap().path()) {
            assert_ne!(path, service.0.paths.state_dir.join("launch.lock"));
        }
    }
    let mut changed = bytes.clone();
    changed.push(b'\n');
    assert!(
        ensure_service(&changed, Path::new(AW), Instant::now() + TIMEOUT)
            .err()
            .unwrap()
            .to_string()
            .contains("revision_mismatch")
    );
    let snapshot = service.0.paths.state_dir.join(format!(
        "config-{}.yaml",
        service.0.client.identity().config_revision
    ));
    assert_eq!(fs::read(snapshot).unwrap(), bytes);
}

#[test]
fn concurrent_launchers_share_one_started_process() {
    let fixture = Fixture::new();
    let bytes = fixture.config("on_demand");
    let services = thread::scope(|scope| {
        let workers: Vec<_> = (0..4)
            .map(|_| {
                scope.spawn(|| ensure_service(&bytes, Path::new(AW), Instant::now() + TIMEOUT))
            })
            .collect();
        workers
            .into_iter()
            .map(|worker| worker.join().unwrap())
            .collect::<Vec<_>>()
    });
    let mut started = Vec::new();
    let mut reused = Vec::new();
    let mut errors = Vec::new();
    for service in services {
        match service {
            Ok(service) if service.started => started.push(Managed(service)),
            Ok(service) => reused.push(service),
            Err(error) => errors.push(error),
        }
    }
    assert!(errors.is_empty(), "concurrent startup failures: {errors:?}");
    assert_eq!(started.len(), 1);
    let service = started.pop().unwrap();
    fixture.register(&service.0);
    for other in reused {
        assert_eq!(other.pid, service.0.pid);
        assert_eq!(other.client.identity(), service.0.client.identity());
    }
}

#[test]
fn external_mode_requires_the_exact_live_configuration() {
    let fixture = Fixture::new();
    let bytes = fixture.config("external");
    let server = aw_service::Server::bind(bytes.clone(), fixture.0.join("state")).unwrap();
    let cancelled = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let signal = std::sync::Arc::clone(&cancelled);
    let worker = thread::spawn(move || server.run(&signal));
    let result = ensure_service(
        &bytes,
        Path::new("/must-not-be-executed"),
        Instant::now() + TIMEOUT,
    );
    cancelled.store(true, Ordering::Release);
    worker.join().unwrap().unwrap();
    let service = result.unwrap();
    assert!(!service.started);
    assert_eq!(service.pid, std::process::id());
    assert!(!fixture.0.join("state/launch.lock").exists());
    assert!(!fixture.0.join("state/service.log").exists());
}

#[test]
fn stale_socket_is_preserved_and_never_triggers_a_replacement_daemon() {
    let fixture = Fixture::new();
    let state = fixture.0.join("state");
    fs::DirBuilder::new().mode(0o700).create(&state).unwrap();
    let socket = state.join("aw.sock");
    let listener = UnixListener::bind(&socket).unwrap();
    fs::set_permissions(&socket, fs::Permissions::from_mode(0o600)).unwrap();
    let inode = fs::metadata(&socket).unwrap().ino();
    drop(listener);
    assert!(ensure_service(
        &fixture.config("on_demand"),
        Path::new(AW),
        Instant::now() + TIMEOUT
    )
    .is_err());
    assert_eq!(fs::metadata(&socket).unwrap().ino(), inode);
    assert!(!state.join("service.log").exists());
}

#[test]
fn on_demand_restarts_after_abnormal_exit() {
    let fixture = Fixture::new();
    let config = fixture.config("on_demand");
    let executable = Path::new(AW);
    let mut old = ensure_service(&config, executable, Instant::now() + TIMEOUT).unwrap();
    assert!(old.started);
    // The unreaped child is owned by this test, so the PID cannot be reused.
    assert_eq!(unsafe { libc::kill(old.pid as i32, libc::SIGKILL) }, 0);
    old.reap_started(Instant::now() + TIMEOUT).unwrap();
    assert!(old.paths.socket.exists());
    assert!(old.paths.semantic_socket().exists());
    assert!(ensure_service(
        &fixture.config("external"),
        executable,
        Instant::now() + TIMEOUT
    )
    .is_err());
    let new = Managed::start(&fixture, &config);
    assert_ne!(
        old.client.identity().generation,
        new.0.client.identity().generation
    );
    assert!(old
        .client
        .call(Operation::Status, Instant::now() + TIMEOUT)
        .unwrap_err()
        .to_string()
        .contains("stale_service"));
}

// SDK discovery starts a detached daemon even when the application is absent.
impl Fixture {
    fn connect_command(&self, timeout_ms: &str) -> Command {
        let mut command = aw();
        command
            .env("XDG_RUNTIME_DIR", &self.0)
            .args(["connect", "--config"])
            .arg(self.0.join("aw.json"))
            .args([
                "--sdk-pid",
                &std::process::id().to_string(),
                "--timeout-ms",
                timeout_ms,
            ]);
        command
    }

    fn connect(&self, timeout_ms: &str) -> String {
        let output = self.connect_command(timeout_ms).output().unwrap();
        assert!(!output.status.success());
        String::from_utf8(output.stderr).unwrap()
    }

    fn record(&self) -> PathBuf {
        fs::read_dir(self.0.join("aw/connections"))
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .find(|path| path.extension().unwrap() == "json")
            .unwrap()
    }

    fn crash(&self) -> EnsuredService {
        let config = self.config("on_demand");
        fs::write(self.0.join("aw.json"), &config).unwrap();
        let mut old = ensure_service(&config, Path::new(AW), Instant::now() + TIMEOUT).unwrap();
        let result = self.connect("600");
        assert_eq!(unsafe { libc::kill(old.pid as i32, libc::SIGKILL) }, 0);
        old.reap_started(Instant::now() + TIMEOUT).unwrap();
        assert!(
            result.contains("sdk_control_application_not_found"),
            "{result}"
        );
        old
    }

    fn redirect(&self) {
        let mut edited: serde_json::Value =
            serde_json::from_slice(&self.config("on_demand")).unwrap();
        edited["spec"]["daemon"]["state_dir"] = json!(self.0.join("other"));
        fs::write(self.0.join("aw.json"), serde_json::to_vec(&edited).unwrap()).unwrap();
    }

    fn stop_sdk_services(&self) {
        for state in ["state", "other"] {
            let socket = self.0.join(state).join("aw.sock");
            let deadline = Instant::now() + TIMEOUT;
            if let Ok(client) = Client::connect(&socket, deadline) {
                let _ = client.call(Operation::Stop, deadline);
                while socket.exists() && Instant::now() < deadline {
                    thread::sleep(Duration::from_millis(5));
                }
                if !thread::panicking() {
                    assert!(!socket.exists());
                }
            }
        }
    }
}

#[test]
fn sdk_reconnect_recovers_its_recorded_endpoint_after_exit() {
    let sdk = Fixture::new();
    let old = sdk.crash();
    let config = sdk.config("on_demand");
    let path = sdk.0.join("aw.json");
    let mut changed = config.clone();
    changed.push(b'\n');
    fs::write(&path, changed).unwrap();
    assert!(sdk.connect("600").contains("service_unavailable"));
    sdk.redirect();
    assert!(sdk.connect("600").contains("service_unavailable"));
    assert!(!sdk.0.join("other").exists());

    fs::write(&path, config).unwrap();
    thread::scope(|scope| {
        for _ in 0..3 {
            scope.spawn(|| {
                let result = sdk.connect("1500");
                assert!(
                    result.contains("sdk_control_application_not_found"),
                    "{result}"
                );
            });
        }
    });
    let new = Client::connect(&old.paths.socket, Instant::now() + TIMEOUT).unwrap();
    assert_ne!(new.identity().generation, old.client.identity().generation);
}

#[test]
fn sdk_redirect_requires_the_previous_service_to_release_ownership() {
    let sdk = Fixture::new();
    let old = sdk.crash();
    // Direct recovery and a child whose launcher exited hold only service.lock.
    let owner = fs::File::open(old.paths.state_dir.join("service.lock")).unwrap();
    owner.lock().unwrap();
    fs::remove_file(&old.paths.socket).unwrap();
    sdk.redirect();
    let result = sdk.connect("600");
    assert!(result.contains("recorded_service_busy"), "{result}");
    assert!(!sdk.0.join("other").exists());

    fs::remove_file(old.paths.semantic_socket()).unwrap();
    drop(owner);
    let result = sdk.connect("600");
    assert!(
        result.contains("sdk_control_application_not_found"),
        "{result}"
    );
    assert!(sdk.0.join("other/aw.sock").exists());
}

#[test]
fn cancelled_lock_waiter_does_not_restart_the_service_or_replace_its_record() {
    let sdk = Fixture::new();
    let old = sdk.crash();
    fs::remove_file(&old.paths.socket).unwrap();
    let record = sdk.record();
    let previous = fs::read(&record).unwrap();
    for lock in [
        record.with_extension("lock"),
        old.paths.state_dir.join("launch.lock"),
    ] {
        let held = fs::File::open(&lock).unwrap();
        held.lock().unwrap();
        let mut waiter = sdk
            .connect_command("5000")
            .stderr(Stdio::piped())
            .spawn()
            .unwrap();

        // Opening the lock confirms the CLI has installed its signal handlers.
        let fds = format!("/proc/{}/fd", waiter.id());
        let deadline = Instant::now() + Duration::from_secs(2);
        while !fs::read_dir(&fds)
            .unwrap()
            .filter_map(|entry| fs::read_link(entry.ok()?.path()).ok())
            .any(|path| path == lock)
        {
            assert!(Instant::now() < deadline, "connect did not reach the lock");
            thread::sleep(Duration::from_millis(5));
        }
        assert_eq!(unsafe { libc::kill(waiter.id() as i32, libc::SIGINT) }, 0);
        let deadline = Instant::now() + Duration::from_secs(1);
        while waiter.try_wait().unwrap().is_none() && Instant::now() < deadline {
            thread::sleep(Duration::from_millis(5));
        }
        let exited = waiter.try_wait().unwrap().is_some();
        drop(held);
        let output = waiter.wait_with_output().unwrap();
        assert!(!old.paths.socket.exists());
        assert_eq!(fs::read(&record).unwrap(), previous);
        assert!(
            exited,
            "cancelled connect waited for the lock to be released"
        );
        assert!(!output.status.success());
        assert!(String::from_utf8_lossy(&output.stderr).contains("cancelled"));
    }
}

#[test]
fn sdk_recovery_keeps_the_config_path_reserved_while_the_socket_is_absent() {
    let sdk = Fixture::new();
    let old = sdk.crash();
    let root = &sdk.0;
    let record = sdk.record();
    let connection = fs::File::open(record.with_extension("lock")).unwrap();
    // Hold startup in the interval between removing and republishing aw.sock.
    let launch = fs::File::open(old.paths.state_dir.join("launch.lock")).unwrap();
    launch.lock().unwrap();
    fs::remove_file(&old.paths.socket).unwrap();
    thread::scope(|scope| {
        let first = scope.spawn(|| sdk.connect("3500"));
        let deadline = Instant::now() + Duration::from_secs(2);
        loop {
            match connection.try_lock() {
                Err(fs::TryLockError::WouldBlock) => break,
                Ok(()) => connection.unlock().unwrap(),
                Err(error) => panic!("{error}"),
            }
            assert!(
                Instant::now() < deadline,
                "startup did not reserve the configuration"
            );
            thread::sleep(Duration::from_millis(5));
        }
        sdk.redirect();
        let start = Instant::now();
        let second = sdk.connect("1400");
        assert!(start.elapsed() >= Duration::from_millis(1300));
        drop(launch);
        assert!(
            second.contains("AW connection is being changed"),
            "{second}"
        );
        assert!(!root.join("other").exists());
        let result = first.join().unwrap();
        assert!(
            result.contains("sdk_control_application_not_found"),
            "{result}"
        );
    });
    let new = Client::connect(&old.paths.socket, Instant::now() + TIMEOUT).unwrap();
    let saved: serde_json::Value = serde_json::from_slice(&fs::read(record).unwrap()).unwrap();
    assert_eq!(saved["socket"], json!(old.paths.socket));
    assert_eq!(saved["identity"], json!(new.identity()));
}

#[test]
fn startup_timeout_terminates_and_reaps_only_its_owned_child() {
    let fixture = Fixture::new();
    let executable = fixture.0.join("unready-provider");
    fs::write(
        &executable,
        b"#!/bin/sh\nprintf '%s\\n' \"$$\" > fixture.pid\nexec /bin/sleep 30\n",
    )
    .unwrap();
    fs::set_permissions(&executable, fs::Permissions::from_mode(0o700)).unwrap();
    let started = Instant::now();
    let (observed, result) = thread::scope(|scope| {
        let worker = scope
            .spawn(|| ensure_service(&fixture.config("on_demand"), &executable, started + TIMEOUT));
        // Observe the child before its startup deadline: timing out before exec
        // cannot demonstrate that the launcher terminated and reaped a process.
        let observation_deadline = started + TIMEOUT / 2;
        let observed = loop {
            if let Ok(text) = fs::read_to_string(fixture.0.join("state/fixture.pid")) {
                if let Ok(pid) = text.trim().parse::<u32>() {
                    break Some((pid, Path::new(&format!("/proc/{pid}")).exists()));
                }
            }
            if worker.is_finished() || Instant::now() >= observation_deadline {
                break None;
            }
            thread::sleep(Duration::from_millis(10));
        };
        (observed, worker.join().unwrap())
    });
    assert!(
        matches!(result, Err(aw_service::Error::Rejected(ref code)) if code == "service_startup_deadline")
    );
    assert!(started.elapsed() < TIMEOUT + Duration::from_secs(5));
    let (pid, was_running) =
        observed.expect("startup fixture did not publish its PID before timeout");
    assert!(was_running, "startup fixture exited before the deadline");
    assert!(!Path::new(&format!("/proc/{pid}")).exists());
    assert!(!fixture.0.join("state/aw.sock").exists());
}

#[test]
fn a_client_clone_can_stop_the_service_before_the_launcher_reaps_it() {
    let fixture = Fixture::new();
    let bytes = fixture.config("on_demand");
    let mut service = Managed::start(&fixture, &bytes);
    // The real launch CLI owns this handle through Agent exit; a client clone
    // remains valid independently of the original launcher-side client value.
    let detached = service.0.client.clone();
    let pid = service.0.pid;
    detached
        .call(Operation::Status, Instant::now() + TIMEOUT)
        .unwrap();
    detached
        .call(Operation::Stop, Instant::now() + TIMEOUT)
        .unwrap();
    service.0.reap_started(Instant::now() + TIMEOUT).unwrap();
    assert!(!Path::new(&format!("/proc/{pid}")).exists());
}
