//! One short policy and command through the service and three native callback dialects.

#[allow(dead_code)]
#[path = "../regression/native.rs"]
mod native;
#[allow(dead_code)]
#[path = "../launcher/support.rs"]
mod support;

use aw_config::{requirements, Deployment, ExpandedPolicy, ShortPolicy};
use aw_service::{Binding, Capabilities, Operation};
use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt, process::Output, time::Instant};
use support::{Fixture, Service, TIMEOUT};

const TARGETS: [&str; 3] = ["qoder", "qoder-sdk", "qwenpaw"];
const EVENTS: [&str; 3] = ["input.submit", "tool.before", "tool.after"];

const SCRIPT: &str = r#"import json, os, signal, subprocess, sys, time
from pathlib import Path
event = json.load(sys.stdin)
case = event['input']['text'] if event['name'] == 'input.submit' else event['tool']['input']['command']
with open('calls', 'a') as calls:
    print(event['agent']['adapter'], event['name'], case, file=calls)
if case == 'exit':
    print('  denied by command  ', file=sys.stderr)
    sys.exit(2)
if case == 'object':
    print(json.dumps({'decision':'block', 'reason':'denied by command'}))
if case == 'error':
    sys.exit(1)
if case == 'malformed':
    print('{')
if case == 'timeout':
    signal.signal(signal.SIGTERM, lambda *_: Path('term').touch())
    child = subprocess.Popen(['/bin/sleep', '10'])
    Path('pids').write_text(f'{os.getpid()} {child.pid}')
    time.sleep(10)
"#;

fn expand(f: &Fixture, mode: &str) -> ExpandedPolicy {
    let mut config = f.document();
    for target in TARGETS {
        config["spec"]["agents"][target] = json!({"adapter":target,"argv":["/bin/true"]});
    }
    let deployment =
        json!({"apiVersion":"aw-deployment/v1alpha1","configuration":config,"capabilities":{}});
    let deployment = Deployment::parse(&serde_json::to_vec(&deployment).unwrap()).unwrap();
    let script = f.root.join("check.py");
    fs::write(&script, SCRIPT).unwrap();
    let command = json!([f.python, script]);
    let policy = json!({"apiVersion":"aw/v1alpha2","providers":{},"hooks":{
        "input.submit":[{"id":"submit","command":command,"reply":"decision","mode":mode,"effect":"block"}],
        "tool.before":[{"id":"before","command":command,"reply":"decision","mode":mode,"tools":["shell"],"timeout_ms":500}],
        "tool.after":[{"id":"after","command":command,"reply":"decision","mode":"best_effort","tools":["shell"]}]
    }});
    ShortPolicy::parse(&serde_json::to_vec(&policy).unwrap())
        .unwrap()
        .expand(&deployment, aw_adapter::policies())
        .unwrap()
}

fn bind(f: &Fixture, service: &Service, adapter: &str, config: &ExpandedPolicy) -> Binding {
    let catalog = aw_adapter::coverage_cells().unwrap();
    let events = EVENTS
        .into_iter()
        .map(|name| {
            let effects = catalog[adapter][name]
                .effects
                .iter()
                .map(|e| e.as_str().into())
                .collect();
            (name.to_owned(), effects)
        })
        .collect();
    let binding: Binding = serde_json::from_value(
        service
            .client
            .call(
                Operation::Bind {
                    target: adapter.into(),
                    capabilities: Capabilities {
                        adapter: adapter.into(),
                        version: "fixture".into(),
                        entrypoint: "fixture".into(),
                        post_permission: false,
                        failure_actions: Default::default(),
                        events,
                    },
                    cwd: f.root.to_str().unwrap().into(),
                    environment: Default::default(),
                },
                Instant::now() + TIMEOUT,
            )
            .unwrap(),
    )
    .unwrap();
    let mut routes = json!({});
    for req in requirements::project(config.configuration(), adapter).unwrap() {
        let [step] = req.steps.as_slice() else {
            panic!("expected one step per target")
        };
        routes[req.event] =
            json!({"budget_ms":req.budget_ms, "steps":{(step.step_id):step.on_error}});
    }
    let path = f.root.join("binding.json");
    fs::write(
        &path,
        json!({"adapter":adapter,"binding":binding,"cwd":f.root,
        "socket":f.root.join("state/aw.sock"),"events":routes})
        .to_string(),
    )
    .unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
    binding
}

fn callback(f: &Fixture, adapter: &str, event: &str, case: &str) -> Output {
    let id = fs::read_to_string("/proc/sys/kernel/random/uuid").unwrap();
    let id = id.trim();
    let payload = match (event, adapter) {
        ("input.submit", "qwenpaw") => {
            json!({"event":event,"session_id":"session","aw_turn_id":id,"input_text":case})
        }
        ("input.submit", _) => json!({"hook_event_name":"UserPromptSubmit","session_id":"session",
            "request_set_id":id,"aw_turn_id":id,"cwd":f.root,"prompt":case}),
        _ => {
            let mut native = native::callback(adapter, event, id, json!({"command":case}), &f.root);
            if adapter == "qwenpaw" {
                native["tool_call"]["name"] = json!("execute_shell_command");
            }
            native
        }
    };
    let path = f.root.join("binding.json");
    let binding: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    let (step, action) = binding["events"][event]["steps"]
        .as_object()
        .unwrap()
        .iter()
        .next()
        .unwrap();
    let mut command = f.command();
    command
        .args(["hook", "--adapter", adapter, "--binding"])
        .arg(path)
        .args([
            "--event",
            event,
            "--step",
            step,
            "--on-error",
            action.as_str().unwrap(),
        ]);
    let output = f.run_input(command, Some(&serde_json::to_vec(&payload).unwrap()));
    let calls = f.root.join("calls");
    assert_eq!(
        fs::read_to_string(&calls).unwrap_or_default(),
        format!("{adapter} {event} {case}\n"),
        "{output:?}"
    );
    fs::remove_file(calls).unwrap();
    output
}

fn assert_stopped(f: &Fixture) {
    assert!(
        !f.root.join("term").exists(),
        "command received cooperative termination"
    );
    let path = f.root.join("pids");
    let pids = fs::read_to_string(&path).unwrap();
    fs::remove_file(path).unwrap();
    assert_eq!(pids.split_whitespace().count(), 2);
    for pid in pids.split_whitespace() {
        if let Ok(stat) = fs::read_to_string(format!("/proc/{pid}/stat")) {
            // An orphan can await collection by init after the group has stopped.
            assert!(
                stat.rsplit_once(')').unwrap().1.starts_with(" Z "),
                "{stat}"
            );
        }
    }
}

#[test]
fn command_hooks_preserve_native_decisions_across_targets() {
    for mode in ["best_effort", "enforce"] {
        let f = Fixture::new();
        let config = expand(&f, mode);
        let service = Service::start(&f, config.configuration().as_value());
        for adapter in TARGETS {
            let binding = bind(&f, &service, adapter, &config);
            for event in EVENTS {
                for case in ["exit", "object", "error", "malformed", "timeout", "silent"] {
                    if case == "timeout" && event != "tool.before" {
                        continue;
                    }
                    let output = callback(&f, adapter, event, case);
                    let blocked = mode == "enforce" && event != "tool.after" && case != "silent";
                    assert_eq!(
                        output.status.code(),
                        Some(if blocked { 2 } else { 0 }),
                        "{adapter}/{event}/{case}: {output:?}"
                    );
                    if case == "timeout" {
                        assert_stopped(&f);
                    }
                    if blocked && matches!(case, "exit" | "object") {
                        if adapter == "qoder-sdk" {
                            assert_eq!(output.stdout, br#""denied by command""#);
                        } else {
                            assert_eq!(output.stderr, b"denied by command\n");
                        }
                    } else if !blocked {
                        let neutral = aw_adapter::select(adapter).unwrap().reply(false);
                        assert_eq!(output.stdout, neutral.stdout);
                        if case == "silent" {
                            assert!(output.stderr.is_empty());
                        } else {
                            assert!(
                                String::from_utf8_lossy(&output.stderr)
                                    .contains("AW optional step failed"),
                                "{output:?}"
                            );
                        }
                    }
                }
            }
            service
                .client
                .call(
                    Operation::ReleaseInstance {
                        instance_id: binding.instance_id,
                    },
                    Instant::now() + TIMEOUT,
                )
                .unwrap();
            service.released(&f);
        }
    }
}
