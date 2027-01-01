//! Resolver and startup-file tests never start a daemon.

use super::*;
use serde_json::json;
use std::{
    os::unix::fs::{symlink, PermissionsExt},
    time::Duration,
};

struct Fixture(PathBuf);
impl Fixture {
    fn new() -> Self {
        // Auto sockets append a revision to this directory. Keep that budget
        // independent of the checkout path, which is longer on cluster runners.
        let mut template = b"/tmp/aw-resolver-XXXXXX\0".to_vec();
        // SAFETY: mkdtemp receives a writable, terminated template and creates
        // an exclusively owned 0700 directory; Drop removes only that directory.
        let pointer = unsafe { libc::mkdtemp(template.as_mut_ptr().cast()) };
        assert!(!pointer.is_null(), "{}", io::Error::last_os_error());
        let name = std::ffi::CStr::from_bytes_with_nul(&template).unwrap();
        Self(PathBuf::from(name.to_str().unwrap()))
    }
}
impl Drop for Fixture {
    fn drop(&mut self) {
        fs::remove_dir_all(&self.0).unwrap();
    }
}
fn config() -> Value {
    json!({"apiVersion":"aw/v1alpha1","kind":"AWConfiguration","metadata":{"name":"launch"},"spec":{
        "daemon":{"startup":"on_demand","endpoint":"auto","state_dir":"auto"},
        "execution":{"guarantee":"native_hook","default_event_budget_ms":1000},
        "audit":{"enabled":true,"payload":"metadata_only"},
        "agents":{"qoder":{"adapter":"qoder","argv":["qodercli"]}},"providers":{},"events":{}}})
}
fn bytes(config: &Value) -> Vec<u8> {
    serde_json::to_vec(config).unwrap()
}

#[test]
fn unready_service_dies_with_its_launching_thread_even_after_exec() {
    use std::os::unix::process::ExitStatusExt;

    // Linux binds the death signal to the spawning thread. Its exit models
    // a lost helper while the new image is still waiting to initialize.
    let mut child = std::thread::spawn(|| {
        let mut command = std::process::Command::new("sleep");
        command.arg("10");
        process::guard_startup(&mut command);
        command.spawn().unwrap()
    })
    .join()
    .unwrap();
    let result = process::wait(&mut child, Instant::now() + Duration::from_secs(2));
    if result.is_err() {
        let _ = child.kill();
    }
    let status = child.wait().unwrap();
    result.unwrap();
    assert_eq!(status.signal(), Some(libc::SIGKILL));
}

#[test]
fn switching_endpoints_reserves_the_old_directory_and_rechecks_the_socket() {
    let fixture = Fixture::new();
    let socket = fixture.0.join("aw.sock");
    let lock = fixture.0.join("service.lock");
    assert!(lock_stopped_service(&socket).unwrap().is_none());
    assert!(!lock.exists());

    let file = fs::File::create(&lock).unwrap();
    file.set_permissions(fs::Permissions::from_mode(0o600))
        .unwrap();
    let guard = lock_stopped_service(&socket).unwrap().unwrap();
    assert!(matches!(file.try_lock(), Err(fs::TryLockError::WouldBlock)));
    drop(guard);
    file.try_lock().unwrap();
    file.unlock().unwrap();

    let _listener = std::os::unix::net::UnixListener::bind(&socket).unwrap();
    assert!(matches!(
        lock_stopped_service(&socket),
        Err(crate::Error::Rejected(code)) if code == "recorded_service_busy"
    ));
    assert!(socket.exists());
}

#[test]
fn auto_paths_are_private_deterministic_and_exact_byte_revision_bound() {
    let fixture = Fixture::new();
    let document = bytes(&config());
    let first = resolve(&document, Some(&fixture.0)).unwrap();
    assert_eq!(first, resolve(&document, Some(&fixture.0)).unwrap());
    assert!(first.state_dir.starts_with(fixture.0.join("aw")));
    assert_eq!(first.config_revision.len(), 64);
    let mut different = document.clone();
    different.push(b'\n');
    let second = resolve(&different, Some(&fixture.0)).unwrap();
    assert_ne!(first.state_dir, second.state_dir);
    assert_ne!(first.config_revision, second.config_revision);
    assert!(!fixture.0.join("aw").exists());
    let fallback = resolve(&document, None).unwrap();
    assert!(fallback
        .state_dir
        .starts_with(format!("/tmp/aw-{}", files::uid())));
}

#[test]
fn explicit_endpoint_infers_state_and_conflicting_paths_are_rejected() {
    let fixture = Fixture::new();
    let mut value = config();
    value["spec"]["daemon"]["endpoint"] = json!(fixture.0.join("state/aw.sock"));
    let paths = resolve(&bytes(&value), None).unwrap();
    assert_eq!(paths.state_dir, fixture.0.join("state"));
    value["spec"]["daemon"]["state_dir"] = json!(fixture.0.join("different"));
    assert!(resolve(&bytes(&value), None).is_err());
    value["spec"]["daemon"]["state_dir"] = json!("auto");
    value["spec"]["daemon"]["endpoint"] = json!(fixture.0.join("other.sock"));
    assert!(resolve(&bytes(&value), None).is_err());
    value["spec"]["daemon"]["endpoint"] = json!("relative/aw.sock");
    assert!(resolve(&bytes(&value), None).is_err());
}

#[test]
fn shared_path_rules_preserve_service_errors_and_component_normalization() {
    for (state, endpoint, code) in [
        ("auto", "/explicit.sock", "daemon_endpoint_must_be_aw_sock"),
        ("auto/", "/run/aw/aw.sock", "service_path_must_be_absolute"),
        ("/run/aw", "auto/", "daemon_path_mismatch"),
        ("/run/aw", "/other/aw.sock", "daemon_path_mismatch"),
        ("/run/../aw", "auto", "service_path_must_be_absolute"),
        ("auto", "/run/../aw.sock", "service_path_must_be_absolute"),
    ] {
        let mut value = config();
        value["spec"]["daemon"]["state_dir"] = json!(state);
        value["spec"]["daemon"]["endpoint"] = json!(endpoint);
        let error =
            aw_config::service_paths::resolve(Path::new(state), Path::new(endpoint)).unwrap_err();
        assert_eq!(error.to_string(), code);
        assert!(matches!(
            resolve(&bytes(&value), None),
            Err(crate::Error::Configuration(
                aw_config::Error::Invariant { .. }
            ))
        ));
    }
    let mut value = config();
    value["spec"]["daemon"]["state_dir"] = json!("/run/aw");
    value["spec"]["daemon"]["endpoint"] = json!("/run/./aw/aw.sock");
    assert_eq!(
        resolve(&bytes(&value), None).unwrap().socket,
        Path::new("/run/aw/aw.sock")
    );
    for (length, accepted) in [(98, true), (99, false)] {
        let state = format!("/{}", "x".repeat(length));
        value["spec"]["daemon"]["state_dir"] = json!(state);
        value["spec"]["daemon"]["endpoint"] = json!("auto");
        let result = resolve(&bytes(&value), None);
        if accepted {
            assert_eq!(result.unwrap().socket.as_os_str().len(), 107);
        } else {
            let error = aw_config::service_paths::resolve(Path::new(&state), Path::new("auto"))
                .unwrap_err();
            assert_eq!(error.to_string(), "service_socket_path_too_long");
            assert!(matches!(
                result,
                Err(crate::Error::Configuration(aw_config::Error::Invariant { path, .. }))
                    if path == "/spec/daemon/state_dir"
            ));
        }
    }
}

#[test]
fn unsafe_runtime_paths_and_overlong_socket_paths_fail_without_fallback() {
    let fixture = Fixture::new();
    let document = bytes(&config());
    fs::set_permissions(&fixture.0, fs::Permissions::from_mode(0o755)).unwrap();
    assert!(resolve(&document, Some(&fixture.0)).is_err());
    fs::set_permissions(&fixture.0, fs::Permissions::from_mode(0o700)).unwrap();
    let alias = fixture.0.join("alias");
    symlink(&fixture.0, &alias).unwrap();
    assert!(resolve(&document, Some(&alias)).is_err());
    assert!(resolve(&document, Some(Path::new("relative"))).is_err());
    let mut value = config();
    value["spec"]["daemon"]["state_dir"] = json!(format!("/{}", "x".repeat(108)));
    assert!(resolve(&bytes(&value), None).is_err());
}

#[test]
fn snapshots_keep_original_bytes_and_reject_existing_content_changes() {
    let fixture = Fixture::new();
    let mut value = config();
    value["spec"]["daemon"]["state_dir"] = json!(fixture.0);
    let mut document = bytes(&value);
    document.push(b'\n');
    let paths = resolve(&document, None).unwrap();
    let snapshot = files::snapshot(&paths, &document).unwrap();
    assert_eq!(fs::read(&snapshot).unwrap(), document);
    assert_eq!(fs::metadata(&snapshot).unwrap().mode() & 0o777, 0o400);
    assert_eq!(files::snapshot(&paths, &document).unwrap(), snapshot);
    fs::set_permissions(&snapshot, fs::Permissions::from_mode(0o600)).unwrap();
    fs::write(&snapshot, b"different").unwrap();
    fs::set_permissions(&snapshot, fs::Permissions::from_mode(0o400)).unwrap();
    assert!(files::snapshot(&paths, &document).is_err());
}

fn snapshot_config(state: &Path) -> (ServicePaths, Vec<u8>) {
    let mut value = config();
    value["spec"]["daemon"]["state_dir"] = json!(state);
    let document = bytes(&value);
    (resolve(&document, None).unwrap(), document)
}

#[test]
fn failed_snapshot_write_leaves_directory_clean_for_retry() {
    const CHILD_STATE: &str = "AW_TEST_FAILED_SNAPSHOT_WRITE_STATE";
    if let Some(state) = std::env::var_os(CHILD_STATE) {
        let (paths, document) = snapshot_config(Path::new(&state));
        let mut limit = libc::rlimit {
            rlim_cur: 0,
            rlim_max: 0,
        };
        // SAFETY: the limit pointers are valid. Signal and limit changes are
        // confined to this child so parallel tests and the retry are unaffected.
        unsafe {
            libc::alarm(30);
            assert_ne!(libc::signal(libc::SIGXFSZ, libc::SIG_IGN), libc::SIG_ERR);
            assert_eq!(libc::getrlimit(libc::RLIMIT_FSIZE, &mut limit), 0);
            limit.rlim_cur = 16;
            assert_eq!(libc::setrlimit(libc::RLIMIT_FSIZE, &limit), 0);
        }
        let error = files::snapshot(&paths, &document).unwrap_err();
        assert!(
            matches!(&error, crate::Error::Io(e) if e.kind() == io::ErrorKind::FileTooLarge),
            "{error}"
        );
        let path = paths
            .state_dir
            .join(format!("config-{}.yaml", paths.config_revision));
        assert!(!path.try_exists().unwrap());
        assert_eq!(fs::read_dir(&paths.state_dir).unwrap().count(), 0);
        return;
    }

    let fixture = Fixture::new();
    let output = std::process::Command::new(std::env::current_exe().unwrap())
        .arg("--exact")
        .arg(std::thread::current().name().unwrap())
        .env(CHILD_STATE, &fixture.0)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "child process failed with status {:?}\nstdout:\n{}\nstderr:\n{}",
        output.status,
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr),
    );
    let (paths, document) = snapshot_config(&fixture.0);
    let path = files::snapshot(&paths, &document).unwrap();
    assert_eq!(fs::read(&path).unwrap(), document);
    assert_eq!(fs::metadata(path).unwrap().mode() & 0o7777, 0o400);
}

#[test]
fn concurrent_snapshots_publish_one_complete_file() {
    let fixture = Fixture::new();
    let (paths, document) = snapshot_config(&fixture.0);
    let expected = paths
        .state_dir
        .join(format!("config-{}.yaml", paths.config_revision));
    let barrier = std::sync::Barrier::new(8);
    std::thread::scope(|scope| {
        let workers: Vec<_> = (0..8)
            .map(|_| {
                scope.spawn(|| {
                    barrier.wait();
                    let path = files::snapshot(&paths, &document).unwrap();
                    assert_eq!(path, expected);
                    assert_eq!(fs::metadata(&path).unwrap().mode() & 0o7777, 0o400);
                    assert_eq!(fs::read(path).unwrap(), document);
                })
            })
            .collect();
        for worker in workers {
            worker.join().unwrap();
        }
    });
    assert_eq!(fs::read_dir(&paths.state_dir).unwrap().count(), 1);
}

#[test]
fn startup_lock_obeys_deadline_and_rejects_symlink_replacement() {
    let fixture = Fixture::new();
    let cancelled = AtomicBool::new(false);
    let lock = |deadline| files::lock(&fixture.0, deadline, &cancelled);
    let probe = || files::lock_existing(&fixture.0, Instant::now() + Duration::from_millis(30));
    assert!(probe().unwrap().is_none());
    assert!(!fixture.0.join("launch.lock").exists());
    let held = lock(Instant::now() + Duration::from_secs(1)).unwrap();
    assert!(probe().is_err());
    let started = Instant::now();
    assert!(lock(started + Duration::from_millis(30)).is_err());
    assert!(started.elapsed() < Duration::from_secs(1));
    drop(held);
    assert!(probe().unwrap().is_some());
    fs::remove_file(fixture.0.join("launch.lock")).unwrap();
    let target = fixture.0.join("target");
    fs::write(&target, b"do not change").unwrap();
    symlink(&target, fixture.0.join("launch.lock")).unwrap();
    assert!(probe().is_err());
    assert!(lock(Instant::now() + Duration::from_secs(1)).is_err());
    assert_eq!(fs::read(target).unwrap(), b"do not change");
}

#[test]
fn external_absence_has_no_filesystem_or_process_side_effects() {
    let fixture = Fixture::new();
    let mut value = config();
    value["spec"]["daemon"]["startup"] = json!("external");
    value["spec"]["daemon"]["state_dir"] = json!(fixture.0.join("missing"));
    assert!(ensure_service(
        &bytes(&value),
        Path::new("/must-not-be-executed"),
        Instant::now() + Duration::from_secs(1)
    )
    .is_err());
    assert_eq!(fs::read_dir(&fixture.0).unwrap().count(), 0);
}

#[test]
fn discovery_status_is_reused_for_readiness_and_semantic_capability() {
    use std::{os::unix::net::UnixListener, thread};

    for (healthy, semantic) in [(true, true), (false, true), (true, false)] {
        let fixture = Fixture::new();
        let mut value = config();
        value["spec"]["daemon"]["state_dir"] = json!(fixture.0.join("state"));
        value["spec"]["daemon"]["startup"] = json!("external");
        let document = bytes(&value);
        let paths = resolve(&document, None).unwrap();
        files::private_directory(&paths.state_dir).unwrap();
        let listener = UnixListener::bind(&paths.socket).unwrap();
        listener.set_nonblocking(true).unwrap();
        fs::set_permissions(&paths.socket, fs::Permissions::from_mode(0o600)).unwrap();
        let deadline = Instant::now() + Duration::from_secs(2);
        thread::scope(|scope| {
            let server = scope.spawn(|| {
                let mut stream = loop {
                    match listener.accept() {
                        Ok((stream, _)) => break stream,
                        Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                            assert!(Instant::now() < deadline);
                            thread::sleep(Duration::from_millis(1));
                        }
                        Err(error) => panic!("fixture accept failed: {error}"),
                    }
                };
                let request: Value = crate::ipc::read(&mut stream, deadline).unwrap();
                assert_eq!(request["operation"]["method"], "status");
                crate::ipc::write(&mut stream, &json!({
                    "api_version":crate::VERSION,
                    "identity":{"generation":"fixture", "config_revision":paths.config_revision},
                    "result":{"pid":std::process::id(), "audit_healthy":healthy,
                        "semantic_endpoint":semantic.then_some("io.sock")},
                    "error":null, "audit_key":null,
                }), deadline).unwrap();
                // Closing the sole listener makes an accidental second discovery fail.
                drop(listener);
            });
            let result = ensure_service(&document, Path::new("/must-not-be-executed"), deadline);
            server.join().unwrap();
            if healthy && semantic {
                assert_eq!(result.unwrap().pid, std::process::id());
            } else {
                let expected = if semantic {
                    "service_audit_unavailable"
                } else {
                    "service_semantic_endpoint_unavailable"
                };
                assert!(
                    matches!(result, Err(crate::Error::Rejected(ref code)) if code == expected)
                );
            }
        });
    }
}

#[test]
fn old_protocol_daemon_is_rejected_before_reuse_or_replacement() {
    use std::{os::unix::net::UnixListener, thread};

    for startup in ["on_demand", "external"] {
        let fixture = Fixture::new();
        let mut value = config();
        value["spec"]["daemon"]["state_dir"] = json!(fixture.0.join("state"));
        value["spec"]["daemon"]["startup"] = json!(startup);
        let document = bytes(&value);
        let paths = resolve(&document, None).unwrap();
        files::private_directory(&paths.state_dir).unwrap();
        let listener = UnixListener::bind(&paths.socket).unwrap();
        listener.set_nonblocking(true).unwrap();
        fs::set_permissions(&paths.socket, fs::Permissions::from_mode(0o600)).unwrap();
        let inode = fs::metadata(&paths.socket).unwrap().ino();
        let deadline = Instant::now() + Duration::from_secs(5);
        let result = thread::scope(|scope| {
            let server = scope.spawn(|| {
                // The old daemon accepts status discovery but cannot parse the
                // new native_environment field in later callback requests.
                for _ in 0..2 {
                    let mut stream = loop {
                        match listener.accept() {
                            Ok((stream, _)) => break stream,
                            Err(error) if error.kind() == io::ErrorKind::WouldBlock => {
                                assert!(Instant::now() < deadline);
                                thread::sleep(Duration::from_millis(5));
                            }
                            Err(error) => panic!("fixture accept failed: {error}"),
                        }
                    };
                    let request: Value = crate::ipc::read(&mut stream, deadline).unwrap();
                    assert_eq!(request["operation"]["method"], "status");
                    crate::ipc::write(&mut stream, &json!({
                        "api_version":"aw-service/v1alpha1",
                        "identity":{"generation":"old-daemon", "config_revision":paths.config_revision},
                        "result":{"pid":std::process::id(), "audit_healthy":true},
                        "error":null, "audit_key":null,
                    }), deadline).unwrap();
                    if request["api_version"] != "aw-service/v1alpha1" {
                        break;
                    }
                }
            });
            let result = ensure_service(&document, Path::new("/must-not-be-executed"), deadline);
            server.join().unwrap();
            result
        });
        assert!(
            matches!(result, Err(crate::Error::Rejected(ref code)) if code == "protocol_version")
        );
        assert_eq!(fs::metadata(&paths.socket).unwrap().ino(), inode);
        assert!(!paths.state_dir.join("service.log").exists());
    }
}
