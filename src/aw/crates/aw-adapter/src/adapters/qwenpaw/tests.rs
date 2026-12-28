use super::*;
use crate::adapter;

#[test]
fn compact_projects_only_the_reply_session_and_attempt() {
    let binding = NativeContext {
        target: "app".into(),
        instance_id: "instance".into(),
        cwd: "/work".into(),
    };
    let native = json!({"event":"compact.before","session_id":"session",
        "compaction":{"id":"attempt","trigger":"automatic"}});
    let event = normalize(&binding, "compact.before", &native).unwrap();
    assert_eq!(event["compaction"], native["compaction"]);
    assert_eq!(event["native"], json!({}));
    assert!(normalize(&binding, "turn.stop", &native).is_err());
}

#[test]
fn session_start_requires_a_native_reply_and_session_id() {
    let binding = NativeContext {
        target: "app".into(),
        instance_id: "instance".into(),
        cwd: "/work".into(),
    };
    let mut native = json!({"event":"session.start","session_id":"session","seam":"on_reply"});
    let normalized = normalize(&binding, "session.start", &native).unwrap();
    assert_eq!(normalized["session_id"], "session");
    assert!(normalized.get("tool").is_none());
    native["seam"] = json!("on_acting");
    assert!(normalize(&binding, "session.start", &native).is_err());
    native["seam"] = json!("on_reply");
    native["session_id"] = Value::Null;
    assert!(normalize(&binding, "session.start", &native).is_err());
}

#[test]
fn turn_stop_retains_native_reply_identity_and_reason() {
    let binding = NativeContext {
        target: "qwenpaw".into(),
        instance_id: "instance".into(),
        cwd: "/work".into(),
    };
    let native = json!({"event":"turn.stop","session_id":"session","turn_id":"reply","reason":"interrupted"});
    let normalized = normalize(&binding, "turn.stop", &native).unwrap();
    assert_eq!(normalized["turn_id"], "reply");
    assert_eq!(normalized["native"]["reason"], "interrupted");
    assert!(normalized.get("tool").is_none());
}

#[test]
fn model_requests_use_the_resident_decision_dialect() -> Result<()> {
    let binding = NativeContext {
        target: "app".into(),
        instance_id: "instance".into(),
        cwd: "/work".into(),
    };
    let event = "model.before_request";
    let mut native = json!({"event":event,"session_id":"session","turn_id":"reply",
        "model_request":{"request_id":"logical","attempt":2,"model":"fallback",
            "api":"chat-completions","body_sha256":"b".repeat(64)}});
    let normalized = normalize(&binding, event, &native)?;
    assert_eq!(normalized["agent"]["adapter"], "qwenpaw");
    assert_eq!(normalized["turn_id"], "reply");
    assert_eq!(normalized["model_request"], native["model_request"]);
    assert_eq!(normalized["native"], json!({}));
    for (effects, expected) in [(json!([]), 0), (json!([{"type":"block"}]), 2)] {
        let output = crate::callback::response(
            &QwenPaw,
            event,
            "block",
            json!({"kind":"provider","status":"ok","effects":effects}),
            "qwenpaw",
            &native,
            &mut Vec::new(),
        )?;
        assert!(matches!(output.exit, Exit::Code(code) if code == expected));
        assert!(output.stdout.is_empty());
    }
    native["model_request"]["messages"] = json!([]);
    assert!(normalize(&binding, event, &native).is_err());
    Ok(())
}

#[test]
fn plugin_checks_model_dependencies_only_for_model_routes_before_ready() {
    let output = std::process::Command::new("python3")
        .current_dir(concat!(env!("CARGO_MANIFEST_DIR"), "/native"))
        .args([
            "-B",
            "-S",
            "-c",
            r#"
import json, os, sys
from unittest.mock import Mock, patch
from unittest import TestCase

for name in ("agentscope.message", "agentscope.middleware", "agentscope.tool",
             "qwenpaw.aw_native", "qwenpaw.aw_resident"):
    sys.modules[name] = Mock(MiddlewareBase=object)
from qwenpaw.plugin import AwPlugin

def register(event):
    hook = dict(event=event, step="check", budget_ms=1000, on_error="block")
    config = dict(executable="aw", binding="file", ready_path="ready", ready_token="token",
                  resident=True, hooks=[hook])
    with patch("pathlib.Path.read_text", return_value=json.dumps(config)):
        AwPlugin().register(api)

os.environ["AW_NATIVE_CONFIG"] = "fixture"
pins = dict(qwenpaw="2.2.2.post1", agentscope="2.0.10", openai="2.33.0", httpx="0.29.0")
for package in pins:
    api = Mock(config={})
    versions = {**pins, package: "unsupported"}
    with patch("importlib.metadata.version", side_effect=versions.__getitem__) as version:
        register("tool.before")
        version.assert_not_called()
        api.register_startup_hook.assert_called_once()
        api.reset_mock()
        with TestCase().assertRaisesRegex(ValueError, "QwenPaw model stack"):
            register("model.before_request")
        api.register_startup_hook.assert_not_called()
with patch("importlib.metadata.version", side_effect=pins.__getitem__):
    register("model.before_request")
    api.register_startup_hook.assert_called_once()
"#,
        ])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn withholding_is_limited_to_the_ordinary_resident_launch() {
    for reloadable in [false, true] {
        let mut prepared = Prepared {
            version: "2.2.3".into(),
            model_stack: true,
            input: LaunchInput {
                document: json!({}),
                target: "target".into(),
                options: adapter::NativeOptions {
                    reloadable,
                    ..Default::default()
                },
                command: aw_exec::CommandSpec {
                    program: "/not-launched".into(),
                    args: vec![],
                    cwd: "/".into(),
                    environment: BTreeMap::new(),
                },
            },
            working: "/".into(),
            interpreter: None,
            plugin: None,
        };
        assert_eq!(
            prepared
                .capabilities()
                .failure_actions
                .contains_key("tool.after"),
            !reloadable
        );
        assert!(!prepared
            .capabilities()
            .events
            .contains_key("model.before_request"));
        prepared.version = "2.2.2.post1".into();
        assert_eq!(
            prepared
                .capabilities()
                .events
                .contains_key("model.before_request"),
            !reloadable
        );
        prepared.model_stack = false;
        let events = prepared.capabilities().events;
        assert!(!events.contains_key("model.before_request"));
        assert_eq!(events.contains_key("compact.before"), !reloadable);
        assert!(events.contains_key("tool.before"));
    }
    for profile in super::super::super::adapter::catalog::PROFILES {
        assert!(profile
            .capabilities("fixture", "fixture")
            .failure_actions
            .is_empty());
    }
}

#[test]
fn replacement_registers_outermost_so_observers_unwind_first() {
    let steps = crate::test_support::replacement_steps_with_native();
    let (events, hooks) = event_routes(
        &json!({"spec":{"events":{},"execution":{"default_event_budget_ms":5000}}}),
        &steps,
        false,
    )
    .unwrap();
    assert_eq!(
        hooks
            .iter()
            .map(|hook| hook["step"].as_str().unwrap())
            .collect::<Vec<_>>(),
        ["compress", "user", "observe"]
    );
    assert!(hooks
        .iter()
        .all(|hook| hook["event_tools"] == json!(["*"]) && hook["step_tools"] == json!(["*"])));
    assert_eq!(
        events["tool.after"].replacement_step.as_deref(),
        Some("compress")
    );
}

#[test]
fn managed_console_uses_private_registry_and_other_modes_keep_native_plugins() {
    for (reloadable, factory, literal) in [
        (false, false, true),
        (true, false, true),
        (false, true, true),
        (false, false, false),
    ] {
        let root = tempfile::tempdir().unwrap();
        let working = root.path().join("home");
        fs::create_dir(&working).unwrap();
        let files = crate::test_support::Artifacts::create(root.path().join("launch"));
        let mut prepared = Prepared {
            input: LaunchInput {
                document: json!({"spec":{"events":{},"execution":{"default_event_budget_ms":5000}}}),
                target: "qwenpaw".into(),
                options: adapter::NativeOptions {
                    reloadable,
                    resident_policy_reload: factory,
                    ..Default::default()
                },
                command: aw_exec::CommandSpec {
                    program: "/venv/bin/qwenpaw".into(),
                    args: vec!["app".into(), "--port".into(), "8096".into()],
                    cwd: root.path().into(),
                    environment: BTreeMap::new(),
                },
            },
            version: "2.1.1b3".into(),
            model_stack: false,
            working: working.clone(),
            interpreter: literal.then(|| "/venv/bin/python3".into()),
            plugin: None,
        };
        let plan = prepared
            .configure(&LaunchContext {
                files: &files,
                binding_path: &files.0.join("binding.json"),
                executable: &root.path().join("aw"),
                steps: &[],
            })
            .unwrap();
        let managed = !reloadable && !factory && literal;
        if managed {
            assert_eq!(plan.command.program, PathBuf::from("/venv/bin/python3"));
            assert_eq!(
                plan.command.args[0],
                files.0.join("qwenpaw-launch.py").as_os_str()
            );
            assert_eq!(plan.command.args[1], "/venv/bin/qwenpaw");
            assert_eq!(&plan.command.args[3..], &["app", "--port", "8096"]);
            assert!(!working.join("plugins").exists());
        } else {
            assert_eq!(plan.command.program, PathBuf::from("/venv/bin/qwenpaw"));
            assert!(!files.0.join("qwenpaw-launch.py").exists());
            assert_eq!(working.join("plugins").exists(), !factory);
        }
        assert_eq!(
            plan.readiness.unwrap().hooks,
            if reloadable { 0 } else { 2 }
        );
        if !factory {
            prepared.finish().unwrap();
            assert!(!working.join("plugins").exists());
            assert!(!files.0.join("plugins").exists());
        }
    }
}
