//! Direct SDK startup must preserve the supervised PID and native exit status.

#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;

use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    fs,
    os::unix::{fs::PermissionsExt, process::ExitStatusExt},
    path::Path,
    process::{Command, Output, Stdio},
    time::{Duration, Instant},
};
use support::{Fixture, Process};

// Reuse the installed fixture packages, SDK build and blocking Provider from aw run.
const PREPARE: &str = r#"
import json, sys
from pathlib import Path
sys.path.insert(0, sys.argv[2])
from instrumentation import SDK, config, node, python
root = Path.cwd()
env = {}
runtime = sys.argv[3]
argv = (python if runtime == "python" else node)(root, env)
document = config(root, runtime, argv + ["configured"])
document["spec"]["providers"]["policy"]["config"]["log"] = str(root / "calls")
if runtime == "python":
    import hashlib
    sys.path.insert(0, str(SDK / "python/src"))
    from aw_sdk.profile_source import function_code_sha256
    from aw_profile_fixture import call_tool

    # The builtin fixture covers tool.before. Pin its synchronous target for both hooks.
    catalog = SDK.parent / "crates/aw-contracts/src/instrumentation/builtin"
    profile = json.loads((catalog / "fixture.python.json").read_text())
    target = profile["targets"][0]
    target["code_sha256"] = function_code_sha256(call_tool)
    target["hooks"]["tool.after"] = {
        "mode": "observe", "effects": ["observe"], "failure_actions": ["report"],
    }
    target["fields"]["result"] = {"from": "result", "codec": "text"}
    profile.update(id="application.tools", origin="custom", targets=[target])
    path = root / "tools.json"
    path.write_text(json.dumps(profile))
    path.chmod(0o400)
    document["spec"]["agents"]["app"]["sdk"] = {"profile_files": [
        {"path": str(path), "sha256": hashlib.sha256(path.read_bytes()).hexdigest()}
    ]}
print(json.dumps([env, document]))
"#;

const PYTHON: &str = r#"
import json, os, sys
from aw_profile_fixture import call_tool
from aw_sdk.transport import AwError

assert os.environ["TEST_SITE_CUSTOMIZE"] == "loaded"
assert os.environ["PYTHONPATH"] == os.environ["TEST_PYTHONPATH"]
assert call_tool("probe", {"command": "allow"}) == "allow"
if "OFFLINE" not in os.environ:
    try:
        call_tool("probe", {"command": "deny"})
    except AwError as error:
        assert error.code == "source_denied"
    else:
        raise AssertionError("expected a policy denial")
print(json.dumps([os.getpid(), sys.argv[1:]]))
sys.exit(int(sys.argv[-1]))
"#;

const NODE: &str = r#"
import assert from "node:assert/strict";
import { createRequire } from "node:module";
const { callTool } = createRequire(import.meta.url)("aw-profile-fixture");
assert.equal(globalThis.appPreloaded, true);
assert.equal(process.env.NODE_OPTIONS, process.env.TEST_NODE_OPTIONS);
assert.equal(callTool("probe", {command: "allow"}), "allow");
if (!process.env.OFFLINE) {
  assert.throws(() => callTool("probe", {command: "deny"}), {name: "SourceDenied"});
}
console.log(JSON.stringify([process.pid, process.argv.slice(2)]));
process.exitCode = Number(process.argv.at(-1));
"#;

fn prepare(fixture: &Fixture, runtime: &str) -> (Command, Value) {
    let mut prepare = Command::new("python3");
    prepare
        .current_dir(&fixture.root)
        .args(["-B", "-c", PREPARE, env!("CARGO_BIN_EXE_aw")])
        .arg(Path::new(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/launcher"))
        .arg(runtime);
    let output = Process::spawn(fixture, prepare).finish_with_timeout(Duration::from_secs(45));
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let (env, document): (BTreeMap<String, String>, Value) =
        serde_json::from_slice(&output.stdout).unwrap();
    let (file, script) = if runtime == "python" {
        ("app.py", PYTHON)
    } else {
        ("app.mjs", NODE)
    };
    fs::write(fixture.root.join(file), script).unwrap();
    let mut command = exec(fixture);
    command.envs(env);
    (command, document)
}

fn exec(fixture: &Fixture) -> Command {
    let mut command = fixture.command();
    command
        .env("XDG_RUNTIME_DIR", &fixture.root)
        .args(["instance", "exec", "--agent", "app", "--directory"])
        .arg(fixture.root.join("startup"));
    command
}

fn run_application(mut command: Command) -> (u32, Output) {
    let mut child = command
        .args(["--", "--help", "--custom-exit", "42"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .spawn()
        .unwrap();
    let pid = child.id();
    let deadline = Instant::now() + Duration::from_secs(40);
    while child.try_wait().unwrap().is_none() {
        if Instant::now() >= deadline {
            let _ = child.kill();
            let output = child.wait_with_output().unwrap();
            panic!(
                "application timed out: {}",
                String::from_utf8_lossy(&output.stderr)
            );
        }
        std::thread::sleep(Duration::from_millis(10));
    }
    (pid, child.wait_with_output().unwrap())
}

struct ServiceGuard<'a>(&'a Fixture);

impl Drop for ServiceGuard<'_> {
    fn drop(&mut self) {
        let socket = self.0.root.join("state/aw.sock");
        if socket.exists() {
            let mut stop = self.0.command();
            stop.args(["service", "stop", "--socket"]).arg(socket);
            let output = self.0.run(stop);
            assert!(
                output.status.success(),
                "{}",
                String::from_utf8_lossy(&output.stderr)
            );
        }
    }
}

fn check_launch(runtime: &str, offline: bool) {
    let fixture = Fixture::new();
    let root = &fixture.root;
    let _service = ServiceGuard(&fixture);
    let (mut command, mut document) = prepare(&fixture, runtime);
    let config = root.join("aw.yaml");
    let spec = &mut document["spec"];
    if offline {
        // The SDK treats ENOTDIR as a hard error if the launcher retries this path.
        fs::write(root.join("state"), "occupied").unwrap();
        spec["events"]["tool.before"]["required"] = json!(false);
        let step = &mut spec["events"]["tool.before"]["steps"][0];
        step["effects"] = json!(["observe"]);
        step["on_error"] = json!("report");
        step["assurance"] = json!("best_effort");
        command.env("OFFLINE", "1");
    } else if runtime == "python" {
        let mut observer = fixture.document();
        fixture.provider(&mut observer);
        spec["providers"]["observer"] = observer["spec"]["providers"]["policy"].take();
        let mut after = observer["spec"]["events"]["tool.after"].take();
        after["steps"][0]["provider"] = json!("observer");
        spec["events"]["tool.after"] = after;
    }
    if runtime == "js" && !offline {
        spec["events"] = json!({});
        let binding = json!({"apiVersion":"aw-deployment/v1alpha1", "configuration":document, "capabilities":{}});
        fs::write(root.join("binding.json"), binding.to_string()).unwrap();
        fs::write(
            &config,
            r#"apiVersion: aw/v1alpha2
providers: {}
hooks:
  tool.before:
    - {id: check, provider: policy, operation: check, effects: [observe, block], mode: enforce}
"#,
        )
        .unwrap();
        command.args(["--binding", "binding.json"]);
    } else {
        fs::write(&config, document.to_string()).unwrap();
    }
    fs::set_permissions(&config, fs::Permissions::from_mode(0o600)).unwrap();
    let (pid, output) = run_application(command);
    assert_eq!(
        output.status.code(),
        Some(42),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap(),
        json!([pid, ["configured", "--help", "--custom-exit", "42"]])
    );
    assert!(!root.join("native-deny").exists());
    if offline {
        assert!(!root.join("calls").exists());
        assert!(!root.join("state/aw.sock").exists());
    } else {
        assert_eq!(
            fs::read_to_string(root.join("calls")).unwrap(),
            "allow\ndeny\n"
        );
    }
    if runtime == "python" && !offline {
        let events: Vec<_> = fs::read_dir(root)
            .unwrap()
            .map(|entry| entry.unwrap().path())
            .filter(|path| {
                path.file_name()
                    .unwrap()
                    .to_string_lossy()
                    .starts_with("provider-")
            })
            .map(|path| serde_json::from_slice::<Value>(&fs::read(path).unwrap()).unwrap())
            .filter(|request| request["method"] == "invoke")
            .map(|request| request["event"]["name"].clone())
            .collect();
        assert_eq!(events, ["tool.after"]);
    }
    let startup = root.join("startup");
    assert_eq!(
        startup.metadata().unwrap().permissions().mode() & 0o777,
        0o700
    );
    let mut files = vec![
        "profile-bootstrap.json",
        "configuration.yaml",
        "deployment.json",
    ];
    if runtime == "python" {
        files.push("sitecustomize.py");
    }
    for name in files {
        assert_eq!(
            startup.join(name).metadata().unwrap().permissions().mode() & 0o777,
            0o400
        );
    }
    let bootstrap: Value =
        serde_json::from_slice(&fs::read(startup.join("profile-bootstrap.json")).unwrap()).unwrap();
    assert_eq!(bootstrap["cooperative"], false);
    assert!(bootstrap.get("ready").is_none());
}

#[test]
fn python_self_attaches_and_preserves_pid_arguments_and_exit() {
    check_launch("python", false);
}

#[test]
fn node_self_attaches_with_an_explicit_binding_and_preserves_pid_arguments_and_exit() {
    check_launch("js", false);
}

#[test]
fn best_effort_profiles_allow_native_execution_without_a_service() {
    for runtime in ["python", "js"] {
        check_launch(runtime, true);
    }
}

#[test]
fn failed_exec_rolls_back_assets_and_a_native_signal_reaches_the_supervisor() {
    let fixture = Fixture::new();
    let _service = ServiceGuard(&fixture);
    let (command, mut document) = prepare(&fixture, "python");
    let config = fixture.root.join("aw.yaml");
    let executable = fixture.root.join("python");
    document["spec"]["agents"]["app"]["argv"][0] = json!(executable);
    fs::write(&config, document.to_string()).unwrap();
    let output = fixture.run(exec(&fixture));
    assert!(!output.status.success());
    assert!(String::from_utf8_lossy(&output.stderr).contains("could not execute"));
    assert!(!fixture.root.join("startup").exists());

    std::os::unix::fs::symlink(&fixture.python, executable).unwrap();
    fs::write(
        fixture.root.join("app.py"),
        "import os, signal\nos.kill(os.getpid(), signal.SIGTERM)\n",
    )
    .unwrap();
    let output = fixture.run(command);
    assert_eq!(
        output.status.signal(),
        Some(libc::SIGTERM),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn invalid_startup_inputs_fail_before_application_code_runs() {
    let fixture = Fixture::new();
    let mut document = fixture.document();
    let root = &fixture.root;
    let startup = root.join("startup");
    let marker = root.join("started");
    document["spec"]["agents"] = json!({"app":{"adapter":"sdk","argv":[fixture.python, "-c", "open('started', 'w').close()"]}});
    let reject = |config: &Value, message: &str| {
        fs::write(root.join("aw.yaml"), config.to_string()).unwrap();
        let output = fixture.run(exec(&fixture));
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert!(
            !output.status.success() && stderr.contains(message),
            "{stderr}"
        );
        assert!(!marker.exists());
    };
    reject(&document, "instrumentation profiles");
    document["spec"]["agents"]["app"]["sdk"] = json!({"profiles":["fixture.python"]});
    fs::create_dir(&startup).unwrap();
    for mode in [0o755, 0o1700] {
        fs::set_permissions(&startup, fs::Permissions::from_mode(mode)).unwrap();
        reject(&document, "0700");
    }
    fs::remove_dir(&startup).unwrap();
    reject(&document, "required AW service unavailable");
    assert!(!startup.exists());
    document["spec"]["daemon"]["startup"] = json!("on_demand");
    fs::write(root.join("state"), "occupied").unwrap();
    reject(&document, "required AW service unavailable");
    assert!(!startup.exists());
}
