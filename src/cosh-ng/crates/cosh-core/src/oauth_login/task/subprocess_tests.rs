use super::*;
use clap::Parser;
use std::io::BufRead;
use std::os::unix::fs::PermissionsExt;
use std::os::unix::process::CommandExt;
use std::process::{Command, Stdio};
use tokio::time::Instant;

use crate::provider::sysom::oauth::client::TEST_IDENTITY_ENDPOINT;
use crate::provider::sysom::oauth::contract::CALLBACK_PORT;
use crate::provider::sysom::oauth::login::run_fixture_handoff;
use crate::provider::sysom::oauth::store::OAuthStore;
use crate::provider::sysom::oauth::test_support::{MemoryBackend, OAuthFixture};

struct FixtureOpener(String, bool);

struct TaskChild {
    process: std::process::Child,
    root: std::path::PathBuf,
    reader: Option<std::thread::JoinHandle<String>>,
    held_input: Option<std::net::TcpStream>,
}

fn accept_input(
    input: &std::net::TcpListener,
    child: &mut TaskChild,
    timeout: std::time::Duration,
) -> std::net::TcpStream {
    let deadline = std::time::Instant::now() + timeout;
    loop {
        match input.accept() {
            Ok((held, _)) => return held,
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                assert!(
                    std::time::Instant::now() < deadline,
                    "wrapper did not connect"
                );
                assert!(
                    child.try_wait().unwrap().is_none(),
                    "wrapper exited before connecting"
                );
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            Err(error) => panic!("wrapper input failed: {error}"),
        }
    }
}

impl std::ops::Deref for TaskChild {
    type Target = std::process::Child;

    fn deref(&self) -> &Self::Target {
        &self.process
    }
}

impl std::ops::DerefMut for TaskChild {
    fn deref_mut(&mut self) -> &mut Self::Target {
        &mut self.process
    }
}

impl Drop for TaskChild {
    fn drop(&mut self) {
        use wait_timeout::ChildExt;

        self.process.stdin.take();
        if let Some(input) = self.held_input.take() {
            let _ = input.shutdown(std::net::Shutdown::Both);
        }
        if self
            .process
            .wait_timeout(std::time::Duration::from_secs(3))
            .ok()
            .flatten()
            .is_none()
        {
            let _ = self.process.kill();
            let _ = self.process.wait();
        }
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(2);
        while helper_running(&self.root) && std::time::Instant::now() < deadline {
            std::thread::sleep(std::time::Duration::from_millis(10));
        }
        if let Some(reader) = self.reader.take() {
            let _ = reader.join();
        }
    }
}

fn helper_running(root: &std::path::Path) -> bool {
    let Ok(pid) = std::fs::read_to_string(root.join("helper-pid")) else {
        return false;
    };
    let output = Command::new("/bin/ps")
        .args(["-o", "stat=", "-p", pid.trim()])
        .output()
        .unwrap();
    let state = String::from_utf8_lossy(&output.stdout);
    !state.trim().is_empty() && !state.trim_start().starts_with('Z')
}

impl BrowserOpener for FixtureOpener {
    fn open(&self, _: &str) -> Result<(), OAuthError> {
        Err(OAuthError::BrowserUnavailable)
    }

    fn open_with_cancel(
        &self,
        url: &str,
        cancel: watch::Receiver<bool>,
        deadline: Instant,
    ) -> Result<(), OAuthError> {
        run_fixture_handoff(
            &self.0,
            url.as_bytes(),
            OAuthError::BrowserUnavailable,
            deadline.into_std(),
            Some(cancel),
        )?;
        if self.1 {
            let state = reqwest::Url::parse(url)
                .unwrap()
                .query_pairs()
                .find(|(name, _)| name == "state")
                .unwrap()
                .1
                .into_owned();
            let mut socket = std::net::TcpStream::connect(("127.0.0.1", CALLBACK_PORT))
                .map_err(|_| OAuthError::CallbackInvalid)?;
            write!(
                socket,
                "GET /callback?state={state}&code=fixture-code HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n"
            )
            .map_err(|_| OAuthError::CallbackInvalid)?;
        }
        Ok(())
    }
}

#[test]
#[ignore = "private child invoked by the bounded subprocess fixture"]
fn private_subprocess_child() {
    let root = std::path::PathBuf::from(std::env::var_os("COSH_TEST_PRIVATE_TASK_ROOT").unwrap());
    let mode = std::env::var("COSH_TEST_PRIVATE_TASK_MODE").unwrap();
    let runtime = tokio::runtime::Builder::new_multi_thread()
        .enable_all()
        .build()
        .unwrap();
    runtime.block_on(async {
        let fixture = OAuthFixture::start().await;
        let expected = crate::provider::sysom::oauth::contract::expected_client_id()
            .unwrap_or("4038181954510891234");
        *fixture.client_id.lock().await = expected.into();
        let backend = Arc::new(MemoryBackend::default());
        let store = Arc::new(OAuthStore::new(&root.join("store"), backend.clone()));
        let mut old = store
            .commit_login(
                &store.read_state().unwrap(),
                expected,
                "old-fixture-refresh",
                None,
            )
            .unwrap()
            .0;
        let program = root.join("helper");
        let callback = mode == "confirm" || mode == "same_owner";
        let waiting = if callback {
            ""
        } else {
            "while os.getppid() == parent:\n    time.sleep(0.02)\n"
        };
        std::fs::write(
            &program,
            format!(
                "#!/usr/bin/env python3\nimport os, pathlib, sys, time\nparent = os.getppid()\npathlib.Path('{}').write_text(str(os.getpid()))\npathlib.Path('{}').write_text(sys.argv[1])\n{waiting}",
                root.join("helper-pid").display(),
                root.join("helper-input").display()
            ),
        )
        .unwrap();
        std::fs::set_permissions(&program, std::fs::Permissions::from_mode(0o700)).unwrap();
        let opener: Arc<dyn BrowserOpener> = Arc::new(FixtureOpener(
            program.to_str().unwrap().into(),
            callback,
        ));
        if mode == "same_owner" {
            let client = TEST_IDENTITY_ENDPOINT.sync_scope(fixture.endpoint.clone(), || {
                Arc::new(OAuthClient::new(crate::auth::oauth::sysom_base()))
            });
            let (_cancel, receiver) = watch::channel(false);
            crate::provider::sysom::oauth::login::run_login(
                client,
                store.clone(),
                opener.clone(),
                LoginParams::default(),
                receiver,
            )
            .await
            .unwrap();
            old = store.read_state().unwrap().active.unwrap();
        }
        let args = crate::cli::CliArgs::try_parse_from([
            "cosh-core",
            "--workspace",
            root.to_str().unwrap(),
            "--oauth-login-task",
            "browser",
        ])
        .unwrap();
        TEST_IDENTITY_ENDPOINT
            .scope(
                fixture.endpoint.clone(),
                crate::auth::oauth::TEST_CONFIG_DIR.scope(
                    root.join("store"),
                    crate::auth::oauth::TEST_BACKEND.scope(
                        backend.clone(),
                        TEST_PARENT_WATCH_DISABLED.scope(
                            mode == "parent_unresponsive",
                            TEST_OPENER.scope(
                                opener,
                                crate::run_execution_until_sigint(crate::run_with_args(args)),
                            ),
                        ),
                    ),
                ),
            )
            .await;
        let state = store.read_state().unwrap();
        std::fs::write(
            root.join("receipt.json"),
            json!({
                "requests":fixture.requests.lock().await.len(),
                "old_login_preserved":state.active.as_ref()==Some(&old),
                "slots":backend.slot_count(),
                "generation":state.active.as_ref().map(|login|login.generation),
            })
            .to_string(),
        )
        .unwrap();
    });
    runtime.shutdown_timeout(std::time::Duration::from_millis(100));
}

#[test]
fn private_subprocess_real_task_confirms_or_cancels_without_leaks() {
    use wait_timeout::ChildExt;

    let _port = crate::provider::sysom::oauth::test_support::OAUTH_PORT_LOCK.blocking_lock();
    for mode in ["confirm", "same_owner", "eof", "terminate", "interrupt"] {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path();
        let child = Command::new(std::env::current_exe().unwrap())
            .args([
                "--exact",
                "oauth_login::task::subprocess_tests::private_subprocess_child",
                "--ignored",
                "--nocapture",
            ])
            .env("COSH_TEST_PRIVATE_TASK_ROOT", root)
            .env("COSH_TEST_PRIVATE_TASK_MODE", mode)
            .env("HOME", root)
            .env_remove("COSH_AI_PROVIDER")
            .env_remove("COSH_MODEL")
            .env_remove("SSH_CONNECTION")
            .env_remove("SSH_TTY")
            .stdin(Stdio::piped())
            .stdout(Stdio::piped())
            .stderr(Stdio::null())
            .process_group(0)
            .spawn()
            .unwrap();
        let mut child = TaskChild {
            process: child,
            root: root.to_owned(),
            reader: None,
            held_input: None,
        };
        let stdout = child.stdout.take().unwrap();
        let (sender, frames) = std::sync::mpsc::channel();
        child.reader = Some(std::thread::spawn(move || {
            let mut output = String::new();
            for line in std::io::BufReader::new(stdout).lines() {
                let line = line.unwrap();
                output.push_str(&line);
                assert!(
                    output.len() <= 16 * 1024,
                    "private fixture output exceeded its budget"
                );
                if let Ok(frame) = serde_json::from_str::<Value>(&line) {
                    let _ = sender.send(frame);
                }
            }
            output
        }));
        let mut phases = Vec::new();
        let confirmation_deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
        if mode == "confirm" || mode == "same_owner" {
            loop {
                let frame = frames
                    .recv_timeout(
                        confirmation_deadline.saturating_duration_since(std::time::Instant::now()),
                    )
                    .unwrap();
                if let Some(phase) = frame["phase"].as_str() {
                    phases.push(phase.to_owned());
                }
                match frame["phase"].as_str() {
                    Some("confirm") => panic!("removed account-confirmation phase was emitted"),
                    Some("done") => break,
                    Some("failed") => panic!("private fixture task failed: {frame}"),
                    _ => {}
                }
            }
        } else {
            let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
            while !root.join("helper-pid").exists() {
                assert!(
                    std::time::Instant::now() < deadline,
                    "fixture helper did not start"
                );
                std::thread::sleep(std::time::Duration::from_millis(10));
            }
            if mode == "eof" {
                child.stdin.take();
            } else {
                nix::sys::signal::kill(
                    nix::unistd::Pid::from_raw(child.id() as i32),
                    if mode == "interrupt" {
                        nix::sys::signal::Signal::SIGINT
                    } else {
                        nix::sys::signal::Signal::SIGTERM
                    },
                )
                .unwrap();
            }
        }
        let status = child
            .wait_timeout(std::time::Duration::from_secs(5))
            .unwrap();
        if status.is_none() {
            child.stdin.take();
        }
        assert!(
            status.is_some_and(|status| status.success()),
            "private fixture task did not exit"
        );
        let output = child.reader.take().unwrap().join().unwrap();
        for private in [
            "1234567890",
            "refresh-canary",
            "secret-canary",
            "token-canary",
            "https://signin.aliyun.com/",
            "fixture-code",
        ] {
            assert!(
                !output.contains(private),
                "private data reached task output"
            );
        }
        let helper: i32 = std::fs::read_to_string(root.join("helper-pid"))
            .unwrap()
            .parse()
            .unwrap();
        assert_eq!(
            nix::sys::signal::kill(nix::unistd::Pid::from_raw(helper), None),
            Err(nix::errno::Errno::ESRCH)
        );
        assert!(std::net::TcpListener::bind(("127.0.0.1", CALLBACK_PORT)).is_ok());
        let receipt: Value =
            serde_json::from_slice(&std::fs::read(root.join("receipt.json")).unwrap()).unwrap();
        assert_eq!(receipt["slots"], 1);
        assert_eq!(
            receipt["old_login_preserved"],
            mode != "confirm" && mode != "same_owner"
        );
        assert_eq!(
            receipt["requests"],
            match mode {
                "confirm" => 2,
                "same_owner" => 4,
                _ => 1,
            }
        );
        if mode == "confirm" {
            assert_eq!(phases, ["waiting", "saving", "done"]);
        } else if mode == "same_owner" {
            assert_eq!(phases, ["waiting", "saving", "done"]);
            assert_eq!(receipt["generation"], 3);
        } else {
            assert!(output.contains("Cosh.OAuth.Cancelled"));
        }
    }
}

#[test]
fn private_subprocess_guard_cleans_up_after_parent_test_unwinds() {
    let _port = crate::provider::sysom::oauth::test_support::OAUTH_PORT_LOCK.blocking_lock();
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    let child = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "oauth_login::task::subprocess_tests::private_subprocess_child",
            "--ignored",
            "--nocapture",
        ])
        .env("COSH_TEST_PRIVATE_TASK_ROOT", root)
        .env("COSH_TEST_PRIVATE_TASK_MODE", "eof")
        .env("HOME", root)
        .env_remove("COSH_AI_PROVIDER")
        .env_remove("COSH_MODEL")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()
        .unwrap();
    let child_pid = child.id();
    let child = TaskChild {
        process: child,
        root: root.to_owned(),
        reader: None,
        held_input: None,
    };
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    while !root.join("helper-pid").exists() {
        assert!(std::time::Instant::now() < deadline);
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    assert!(
        std::panic::catch_unwind(std::panic::AssertUnwindSafe(move || {
            let _owned = child;
            panic!("synthetic parent test failure");
        }))
        .is_err()
    );
    for pid in [
        child_pid as i32,
        std::fs::read_to_string(root.join("helper-pid"))
            .unwrap()
            .parse()
            .unwrap(),
    ] {
        assert_eq!(
            nix::sys::signal::kill(nix::unistd::Pid::from_raw(pid), None),
            Err(nix::errno::Errno::ESRCH)
        );
    }
    let receipt: Value =
        serde_json::from_slice(&std::fs::read(root.join("receipt.json")).unwrap()).unwrap();
    assert_eq!(receipt["old_login_preserved"], true);
    assert_eq!(receipt["requests"], 1);
    assert!(std::net::TcpListener::bind(("127.0.0.1", CALLBACK_PORT)).is_ok());
}

#[test]
fn private_subprocess_guard_cleans_up_after_core_is_forcefully_stopped() {
    let _port = crate::provider::sysom::oauth::test_support::OAUTH_PORT_LOCK.blocking_lock();
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    let child = Command::new(std::env::current_exe().unwrap())
        .args([
            "--exact",
            "oauth_login::task::subprocess_tests::private_subprocess_child",
            "--ignored",
            "--nocapture",
        ])
        .env("COSH_TEST_PRIVATE_TASK_ROOT", root)
        .env("COSH_TEST_PRIVATE_TASK_MODE", "eof")
        .env("HOME", root)
        .env_remove("COSH_AI_PROVIDER")
        .env_remove("COSH_MODEL")
        .stdin(Stdio::piped())
        .stdout(Stdio::null())
        .stderr(Stdio::null())
        .process_group(0)
        .spawn()
        .unwrap();
    let mut child = TaskChild {
        process: child,
        root: root.to_owned(),
        reader: None,
        held_input: None,
    };
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(10);
    while !root.join("helper-pid").exists() {
        assert!(std::time::Instant::now() < deadline);
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    assert!(helper_running(root));
    child.kill().unwrap();
    drop(child);
    assert!(!helper_running(root));
    assert!(std::net::TcpListener::bind(("127.0.0.1", CALLBACK_PORT)).is_ok());
}

#[test]
fn private_subprocess_parent_death_cancels_without_committing() {
    use wait_timeout::ChildExt;

    let _port = crate::provider::sysom::oauth::test_support::OAUTH_PORT_LOCK.blocking_lock();
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    let stderr_path = root.join("wrapper-stderr");
    let input = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    input.set_nonblocking(true).unwrap();
    let input_port = input.local_addr().unwrap().port();
    let wrapper = Command::new("python3")
        .args([
            "-c",
            "import os,pathlib,socket,subprocess,sys,time; root=pathlib.Path(os.environ['COSH_TEST_PRIVATE_TASK_ROOT']); source=socket.create_connection(('127.0.0.1',int(os.environ['COSH_TEST_PRIVATE_TASK_INPUT_PORT']))); child=subprocess.Popen([sys.argv[1],'--exact','oauth_login::task::subprocess_tests::private_subprocess_child','--ignored','--nocapture'],stdin=source,stdout=sys.stdout,stderr=sys.stderr); root.joinpath('core-pid').write_text(str(child.pid)); deadline=time.monotonic()+10;\nwhile not root.joinpath('helper-pid').exists():\n    if time.monotonic()>deadline: child.terminate(); child.wait(); os._exit(1)\n    time.sleep(0.01)\nos._exit(0)\n",
        ])
        .arg(std::env::current_exe().unwrap())
        .env("COSH_TEST_PRIVATE_TASK_ROOT", root)
        .env("COSH_TEST_PRIVATE_TASK_INPUT_PORT", input_port.to_string())
        .env("COSH_TEST_PRIVATE_TASK_MODE", "eof")
        .env("HOME", root)
        .env_remove("COSH_AI_PROVIDER")
        .env_remove("COSH_MODEL")
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::from(std::fs::File::create(&stderr_path).unwrap()))
        .process_group(0)
        .spawn()
        .unwrap();
    let mut wrapper = TaskChild {
        process: wrapper,
        root: root.to_owned(),
        reader: None,
        held_input: None,
    };
    wrapper.held_input = Some(accept_input(
        &input,
        &mut wrapper,
        std::time::Duration::from_secs(5),
    ));
    let stdout = wrapper.stdout.take().unwrap();
    wrapper.reader = Some(std::thread::spawn(move || {
        let mut output = String::new();
        for line in std::io::BufReader::new(stdout).lines() {
            output.push_str(&line.unwrap());
            assert!(output.len() <= 16 * 1024);
        }
        output
    }));
    let status = wrapper
        .wait_timeout(std::time::Duration::from_secs(12))
        .unwrap();
    if status.is_some_and(|status| !status.success()) {
        if let Some(input) = wrapper.held_input.take() {
            let _ = input.shutdown(std::net::Shutdown::Both);
        }
        let output = wrapper.reader.take().unwrap().join().unwrap();
        panic!(
            "parent wrapper failed: {status:?}; output={output}; stderr={}",
            std::fs::read_to_string(&stderr_path).unwrap()
        );
    }
    assert!(
        status.is_some_and(|status| status.success()),
        "parent wrapper did not exit: {status:?}; stderr={}",
        std::fs::read_to_string(&stderr_path).unwrap()
    );
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    while !root.join("receipt.json").exists() || helper_running(root) {
        assert!(
            std::time::Instant::now() < deadline,
            "orphan task did not cancel"
        );
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    let output = wrapper.reader.take().unwrap().join().unwrap();
    assert!(output.contains("Cosh.OAuth.Cancelled"));
    assert!(!output.contains("refresh-canary"));
    let receipt: Value =
        serde_json::from_slice(&std::fs::read(root.join("receipt.json")).unwrap()).unwrap();
    assert_eq!(receipt["old_login_preserved"], true);
    assert_eq!(receipt["requests"], 1);
    assert!(std::net::TcpListener::bind(("127.0.0.1", CALLBACK_PORT)).is_ok());
}

#[test]
fn private_subprocess_input_connection_failure_is_bounded() {
    let directory = tempfile::tempdir().unwrap();
    let input = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    input.set_nonblocking(true).unwrap();
    let process = Command::new("/bin/sh")
        .args(["-c", "exit 7"])
        .spawn()
        .unwrap();
    let mut child = TaskChild {
        process,
        root: directory.path().to_owned(),
        reader: None,
        held_input: None,
    };
    let started = std::time::Instant::now();
    assert!(std::panic::catch_unwind(std::panic::AssertUnwindSafe(|| {
        accept_input(&input, &mut child, std::time::Duration::from_millis(200))
    }))
    .is_err());
    drop(child);
    assert!(started.elapsed() < std::time::Duration::from_secs(1));
}

#[test]
fn private_subprocess_input_guard_cancels_a_task_without_parent_notification() {
    let _port = crate::provider::sysom::oauth::test_support::OAUTH_PORT_LOCK.blocking_lock();
    let directory = tempfile::tempdir().unwrap();
    let root = directory.path();
    let input = std::net::TcpListener::bind("127.0.0.1:0").unwrap();
    input.set_nonblocking(true).unwrap();
    let wrapper = Command::new("python3")
        .args(["-c", "import os,socket,subprocess,sys; source=socket.create_connection(('127.0.0.1',int(os.environ['COSH_TEST_PRIVATE_TASK_INPUT_PORT']))); child=subprocess.Popen([sys.argv[1],'--exact','oauth_login::task::subprocess_tests::private_subprocess_child','--ignored','--nocapture'],stdin=source,stdout=sys.stdout,stderr=sys.stderr); child.wait()"])
        .arg(std::env::current_exe().unwrap())
        .env("COSH_TEST_PRIVATE_TASK_ROOT", root)
        .env("COSH_TEST_PRIVATE_TASK_INPUT_PORT", input.local_addr().unwrap().port().to_string())
        .env("COSH_TEST_PRIVATE_TASK_MODE", "parent_unresponsive")
        .env("HOME", root)
        .env_remove("COSH_AI_PROVIDER")
        .env_remove("COSH_MODEL")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn().unwrap();
    let mut wrapper = TaskChild {
        process: wrapper,
        root: root.to_owned(),
        reader: None,
        held_input: None,
    };
    wrapper.held_input = Some(accept_input(
        &input,
        &mut wrapper,
        std::time::Duration::from_secs(5),
    ));
    let stdout = wrapper.stdout.take().unwrap();
    wrapper.reader = Some(std::thread::spawn(move || {
        std::io::BufReader::new(stdout)
            .lines()
            .map(|line| line.unwrap())
            .collect::<String>()
    }));
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
    while !root.join("helper-pid").exists() {
        assert!(std::time::Instant::now() < deadline);
        std::thread::sleep(std::time::Duration::from_millis(10));
    }
    let started = std::time::Instant::now();
    drop(wrapper);
    assert!(started.elapsed() < std::time::Duration::from_secs(4));
    assert!(!helper_running(root));
    assert!(root.join("receipt.json").exists());
    assert!(std::net::TcpListener::bind(("127.0.0.1", CALLBACK_PORT)).is_ok());
}
