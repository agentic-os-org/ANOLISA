//! Verify service ancestry and reaping across direct exec.

use super::{best_effort, prepare, support, Fixture, Process, ServiceGuard};
use serde_json::{json, Value};
use std::{
    fs,
    os::unix::{fs::PermissionsExt, process::CommandExt},
    process::Command,
    time::Instant,
};

pub(super) fn subreaper(fixture: &Fixture) -> (Command, Value) {
    let (mut command, document) = prepare(fixture, "python");
    set_subreaper(&mut command);
    (command, document)
}

fn set_subreaper(command: &mut Command) {
    // SAFETY: only the child makes this prctl syscall before exec. The test
    // runner and the independently started service retain their own settings.
    unsafe {
        command.pre_exec(|| {
            if libc::prctl(libc::PR_SET_CHILD_SUBREAPER, 1, 0, 0, 0) == -1 {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
}

pub(super) fn check_service_reaping(fixture: &Fixture, command: Command, stop: impl FnOnce()) {
    let root = &fixture.root;
    fs::write(
        root.join("app.py"),
        r#"
import os, time
from pathlib import Path
from aw_profile_fixture import call_tool
from aw_sdk.transport import AwError
try:
    call_tool("probe", {"command": "deny"})
except AwError as error:
    assert error.code == "source_denied"
else:
    raise AssertionError("expected a policy denial")
Path("pid").write_text(str(os.getpid()))
time.sleep(60)
"#,
    )
    .unwrap();
    let mut app = Process::spawn(fixture, command);
    let pid = root.join("pid");
    app.wait_until("application startup", support::TIMEOUT, |_| {
        Ok((
            fs::read_to_string(&pid).is_ok_and(|s| !s.is_empty()),
            "waiting for PID".into(),
        ))
    })
    .unwrap();
    let app_pid = fs::read_to_string(pid).unwrap();
    let (_, status) = aw_service::Client::connect_with_status(
        root.join("state/aw.sock"),
        Instant::now() + support::TIMEOUT,
    )
    .unwrap();
    let stat = format!("/proc/{}/stat", status["pid"].as_u64().unwrap());
    let before = fs::read_to_string(&stat).unwrap();
    let parent = before
        .rsplit_once(')')
        .unwrap()
        .1
        .split_whitespace()
        .nth(1)
        .unwrap();
    stop();
    app.wait_until(
        "service reaping",
        support::TIMEOUT,
        |_| match fs::read_to_string(&stat) {
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                Ok((true, "reaped".into()))
            }
            Err(error) => Err(error.to_string()),
            Ok(state) => Ok((false, state)),
        },
    )
    .unwrap();
    assert_ne!(parent, app_pid);
}

#[test]
fn on_demand_subreaper_reports_the_independent_service_revision_mismatch() {
    let fixture = Fixture::new();
    let (command, mut document) = subreaper(&fixture);
    let _service = support::Service::start(&fixture, &document);
    document["metadata"]["name"] = json!("different-revision");
    fs::write(fixture.root.join("aw.yaml"), document.to_string()).unwrap();
    let output = fixture.run(command);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success(), "{stderr}");
    assert!(
        stderr.contains("on-demand AW service requires an ancestor reaper"),
        "{stderr}"
    );
    assert!(stderr.contains("service_revision_mismatch"), "{stderr}");
    assert!(!fixture.root.join("startup").exists());
}

// The launcher keeps its subreaper flag across exec. Its child stays alive
// until the service exits or the native application releases it.
const LAUNCHER: &str = r#"
import os, subprocess, sys, time
from pathlib import Path

aw = sys.argv[1]
state = Path.cwd() / "state"
reader, writer = os.pipe()
parent = os.fork()
if parent == 0:
    os.close(reader)
    with subprocess.Popen([aw, "service", "serve", "--config", "aw.yaml",
                           "--state-dir", state]) as service:
        try:
            deadline = time.monotonic() + 6
            while service.poll() is None and time.monotonic() < deadline:
                if (state / "aw.sock").exists():
                    status = subprocess.run([aw, "service", "status", "--socket", state / "aw.sock"],
                                            stdout=subprocess.DEVNULL, timeout=3)
                    if status.returncode == 0:
                        break
                time.sleep(0.01)
            else:
                sys.exit("descendant service failed to become ready")
            os.write(writer, str(service.pid).encode())
            os.close(writer)
            service.wait(timeout=20)
        finally:
            if service.poll() is None:
                service.kill()
    os._exit(0)

os.close(writer)
ready = os.read(reader, 32)
os.close(reader)
if not ready:
    os.waitpid(parent, 0)
    sys.exit("intermediate process exited before service readiness")
pid = int(ready)
assert int(Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()[1]) == parent
os.environ.update(INTERMEDIATE=str(parent), SERVICE=str(pid), CLI=aw)
os.execv(aw, sys.argv[1:])
"#;

const NATIVE_APP: &str = r#"
import os, signal, subprocess, sys
from pathlib import Path

Path("started").touch()
assert "aw_sdk.profile_preload" not in sys.modules
parent = int(os.environ["INTERMEDIATE"])
service = int(os.environ["SERVICE"])
children = Path(f"/proc/self/task/{os.getpid()}/children")
assert children.read_text().split() == [str(parent)]

# Linux transfers the caller's existing service to the subreaper. Reap
# that known process and check that AW did not start another one.
os.kill(parent, signal.SIGTERM)
os.waitpid(parent, 0)
assert children.read_text().split() == [str(service)]
subprocess.run([os.environ["CLI"], "service", "stop", "--socket", Path.cwd() / "state/aw.sock"],
               check=True, timeout=4)
assert os.waitpid(service, 0) == (service, 0)
assert not children.read_text().strip()
"#;

fn python_launcher(fixture: &Fixture, template: &Command, script: &str) -> Command {
    let mut command = Command::new(&fixture.python);
    command
        .current_dir(&fixture.root)
        .env_clear()
        .envs(template.get_envs().filter_map(|(k, v)| v.map(|v| (k, v))))
        .args(["-B", "-c", script])
        .arg(template.get_program())
        .args(template.get_args());
    command
}

fn check_descendant(startup: &str, optional: bool) {
    let fixture = Fixture::new();
    let _service = ServiceGuard(&fixture);
    let (template, mut document) = prepare(&fixture, "python");
    document["spec"]["daemon"]["startup"] = json!(startup);
    if optional {
        best_effort(&mut document["spec"]);
    }
    let root = &fixture.root;
    fs::write(root.join("aw.yaml"), document.to_string()).unwrap();
    fs::write(root.join("app.py"), NATIVE_APP).unwrap();
    let mut command = python_launcher(&fixture, &template, LAUNCHER);
    set_subreaper(&mut command);
    let output = fixture.run(command);
    let stderr = String::from_utf8_lossy(&output.stderr);
    if optional {
        assert!(output.status.success(), "{startup}: {stderr}");
        assert!(root.join("started").exists());
    } else {
        assert!(!output.status.success(), "{startup}: {stderr}");
        assert!(
            stderr.contains("the application cannot own the AW service process"),
            "{startup}: {stderr}"
        );
        assert!(!root.join("started").exists());
        assert!(!root.join("startup").exists());
    }
}

#[test]
fn subreaper_rejects_required_service_below_a_live_intermediate_process() {
    for startup in ["on_demand", "external"] {
        check_descendant(startup, false);
    }
}

#[test]
fn subreaper_runs_natively_with_only_the_callers_existing_descendants() {
    for startup in ["on_demand", "external"] {
        check_descendant(startup, true);
    }
}

const IGNORE_SIGCHLD: &str = r#"
import os, signal, sys, time
from pathlib import Path

signal.signal(signal.SIGCHLD, signal.SIG_IGN)
if not Path("state/aw.sock").exists():
    child = os.fork()
    if child == 0:
        deadline = time.monotonic() + 6
        while not Path("state/launch.lock").exists() and time.monotonic() < deadline:
            time.sleep(0.001)
        os._exit(0)
os.execv(sys.argv[1], sys.argv[1:])
"#;

const CHECK_CHILDREN: &str = r#"
import os, signal, sys, time
from pathlib import Path
from aw_profile_fixture import call_tool
pid = os.getpid()
children = Path(f"/proc/self/task/{pid}/children")
# The kernel must reap the caller's child without an application wait.
deadline = time.monotonic() + 2
while children.read_text().strip() and time.monotonic() < deadline:
    time.sleep(0.01)
assert not children.read_text().strip()
assert call_tool("probe", {"command": "allow"}) == "allow"
print(pid, int(signal.getsignal(signal.SIGCHLD) == signal.SIG_IGN))
sys.exit(42)
"#;

fn check_application(command: Command, ignored: bool) {
    let (pid, output) = super::run_application(command);
    assert_eq!(
        output.status.code(),
        Some(42),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        output.stdout,
        format!("{pid} {}\n", u8::from(ignored)).as_bytes()
    );
}

#[test]
fn ignored_sigchld_preserves_service_startup_and_application_settings() {
    for startup in ["external", "on_demand"] {
        for optional in [false, true] {
            let fixture = Fixture::new();
            let root = &fixture.root;
            let (template, mut document) = prepare(&fixture, "python");
            document["spec"]["daemon"]["startup"] = json!(startup);
            if optional {
                best_effort(&mut document["spec"]);
            }
            let _guard = ServiceGuard(&fixture);
            let _external =
                (startup == "external").then(|| support::Service::start(&fixture, &document));
            fs::write(root.join("aw.yaml"), document.to_string()).unwrap();
            fs::write(root.join("app.py"), CHECK_CHILDREN).unwrap();
            let command = python_launcher(&fixture, &template, IGNORE_SIGCHLD);
            check_application(command, true);
            assert_eq!(fs::read_to_string(root.join("calls")).unwrap(), "allow\n");
        }
    }
}

#[test]
fn auto_reaped_helper_still_reports_startup_failure() {
    for optional in [false, true] {
        let fixture = Fixture::new();
        let root = &fixture.root;
        let (template, mut document) = prepare(&fixture, "python");
        if optional {
            best_effort(&mut document["spec"]);
        }
        fs::write(root.join("aw.yaml"), document.to_string()).unwrap();
        fs::write(root.join("app.py"), CHECK_CHILDREN).unwrap();
        let state = root.join("state");
        fs::create_dir(&state).unwrap();
        fs::set_permissions(&state, fs::Permissions::from_mode(0o700)).unwrap();
        let log = state.join("service.log");
        fs::write(&log, "").unwrap();
        fs::set_permissions(log, fs::Permissions::from_mode(0o644)).unwrap();
        let command = python_launcher(&fixture, &template, IGNORE_SIGCHLD);
        if optional {
            check_application(command, true);
        } else {
            let output = fixture.run(command);
            let stderr = String::from_utf8_lossy(&output.stderr);
            assert_eq!(output.status.code(), Some(1), "{stderr}");
            assert!(stderr.contains("unsafe_service_startup_file"), "{stderr}");
            assert!(!root.join("startup").exists());
        }
        assert!(state.join("launch.lock").exists());
        assert!(!root.join("calls").exists());
    }
}

#[test]
fn service_socket_permissions_apply_to_ordinary_and_subreaper_launches() {
    for optional in [false, true] {
        let fixture = Fixture::new();
        let root = &fixture.root;
        let (template, mut document) = prepare(&fixture, "python");
        document["spec"]["daemon"]["startup"] = json!("external");
        if optional {
            best_effort(&mut document["spec"]);
        }
        let _service = support::Service::start(&fixture, &document);
        fs::write(root.join("aw.yaml"), document.to_string()).unwrap();
        fs::write(root.join("app.py"), CHECK_CHILDREN).unwrap();
        let calls = root.join("calls");
        for mode in [0o600, 0o640] {
            fs::set_permissions(root.join("state/aw.sock"), fs::Permissions::from_mode(mode))
                .unwrap();
            for reaper in [false, true] {
                let mut command = super::exec(&fixture);
                command.envs(template.get_envs().filter_map(|(k, v)| v.map(|v| (k, v))));
                if reaper {
                    set_subreaper(&mut command);
                }
                if mode == 0o640 && !optional {
                    let output = fixture.run(command);
                    let stderr = String::from_utf8_lossy(&output.stderr);
                    assert_eq!(output.status.code(), Some(1), "{stderr}");
                    assert!(stderr.contains("unsafe_service_socket"), "{stderr}");
                    assert!(!root.join("startup").exists());
                } else {
                    check_application(command, false);
                    fs::remove_dir_all(root.join("startup")).unwrap();
                }
                if mode == 0o600 {
                    assert_eq!(fs::read_to_string(&calls).unwrap(), "allow\n");
                    fs::remove_file(&calls).unwrap();
                } else {
                    assert!(!calls.exists());
                }
            }
        }
    }
}
