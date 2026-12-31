//! Manifest expansion, composition and Host admission with the real Provider.

use super::*;
use aw_host::{AdapterCapabilities, FailureAction, Host, ProcessContext, StepOutput};
use std::{collections::BTreeMap, sync::atomic::AtomicBool};

fn deployment(manifest: &Value, adapter: &str, argv: Value) -> aw_config::Deployment {
    let mut base: Value = serde_yaml_ng::from_str(include_str!("../../examples/aw.yaml")).unwrap();
    base["spec"]["agents"] = json!({"target":{"adapter":adapter,"argv":["/agent"]}});
    base["spec"]["providers"]["security"]["transport"]["argv"] = argv;
    base["spec"]["events"] = json!({});
    base["spec"]["providers"]["security"]["config"] = json!({});
    let binding = json!({
        "apiVersion":"aw-deployment/v1alpha1",
        "configuration":base,
        "capabilities":{"security":manifest}
    });
    aw_config::Deployment::parse(&serde_json::to_vec(&binding).unwrap()).unwrap()
}

fn expand(
    deployment: &aw_config::Deployment,
    selected: Value,
) -> Result<aw_config::ExpandedPolicy, aw_config::Error> {
    let source = json!({"apiVersion":"aw/v1alpha2","providers":{"security":selected}});
    aw_config::ShortPolicy::parse(&serde_json::to_vec(&source).unwrap())?
        .expand(deployment, aw_adapter::policies())
}

#[test]
fn advertised_capabilities_expand_and_match_the_provider() {
    let manifest: Value = serde_json::from_str(include_str!("../../capabilities.json")).unwrap();
    let deployment = deployment(&manifest, "qoder", json!(["/security"]));
    let cli = Path::new("/unused-cli");
    let description = run(
        json!({"api_version":VERSION,"method":"describe","request_id":"d"}),
        cli,
    );
    for (name, cap) in manifest["capabilities"].as_object().unwrap() {
        let binding = &cap["bindings"][0];
        let operation = description["operations"]
            .as_array()
            .unwrap()
            .iter()
            .find(|op| op["name"] == binding["operation"])
            .unwrap();
        assert_eq!(operation["events"], json!([binding["event"]]));
        for effect in binding["effects"].as_array().unwrap() {
            assert!(operation["effects"].as_array().unwrap().contains(effect));
        }
        for mode in cap["modes"].as_array().unwrap() {
            let expanded = expand(&deployment, json!({name:mode})).unwrap();
            let spec = &expanded.configuration().as_value()["spec"];
            let config = &spec["providers"]["security"]["config"];
            let validated = run(
                json!({"api_version":VERSION,"method":"validate_config","request_id":"v","config":config}),
                cli,
            );
            assert_eq!(validated["status"], "ok", "{name} {mode}");
            let step = &spec["events"][binding["event"].as_str().unwrap()]["steps"][0];
            if name.starts_with("shell_") {
                assert_eq!(step["match"]["tools"], json!(["native:qoder:Bash"]));
            } else {
                assert!(step.get("match").is_none());
            }
            if binding["event"] == "tool.after" {
                assert_eq!(step["operation"], "scan_tool_output");
                assert_eq!(step["optional_tool_input"], true);
                assert_eq!(step["effects"], binding["effects"]);
            }
        }
    }
}

#[test]
fn output_capabilities_select_scope_action_and_threshold() {
    let manifest: Value = serde_json::from_str(include_str!("../../capabilities.json")).unwrap();
    for scope in ["shell", "tool"] {
        for (suffix, action) in [
            ("output_observe", "observe"),
            ("output_mask", "mask"),
            ("output_withhold", "replace_result"),
            ("secret_mask", "mask"),
        ] {
            let cap = &manifest["capabilities"][format!("{scope}_{suffix}")];
            let mut pii = json!({"input_mode":"observe","output_mode":action});
            if suffix == "secret_mask" {
                pii["min_severity"] = json!("deny");
            }
            assert_eq!(cap["config"]["pii"], pii);
            let binding = &cap["bindings"][0];
            assert_eq!(binding["event"], "tool.after");
            if action == "observe" {
                assert_eq!(cap["modes"], json!(["best_effort"]));
                assert_eq!(binding["effects"], json!(["observe"]));
            } else {
                assert_eq!(cap["modes"], json!(["enforce", "best_effort"]));
                assert_eq!(binding["effects"], json!(["observe", "replace_result"]));
            }
        }
    }
}

const MODES: [&str; 2] = ["enforce", "best_effort"];

#[test]
fn session_directory_modes_compose_with_scanning_and_output_masks() {
    let manifest = serde_json::from_str(include_str!("../../capabilities.json")).unwrap();
    let binding = deployment(&manifest, "qoder", json!(["/security"]));
    let optional = [None, Some("enforce"), Some("best_effort")];
    for mode in MODES {
        for scan in optional {
            for shell in optional {
                for all in optional {
                    let mut selected = json!({"session_dir_isolation":mode});
                    for (key, value) in [
                        ("shell_scan", scan),
                        ("shell_output_mask", shell),
                        ("tool_output_mask", all),
                    ] {
                        if let Some(value) = value {
                            selected[key] = json!(value);
                        }
                    }
                    let policy = expand(&binding, selected.clone())
                        .unwrap_or_else(|e| panic!("{selected}: {e}"));
                    check_composition(&policy, mode, scan, shell, all);
                }
            }
        }
    }
}

fn check_composition(
    policy: &aw_config::ExpandedPolicy,
    mode: &str,
    scan: Option<&str>,
    shell: Option<&str>,
    all: Option<&str>,
) {
    let spec = &policy.configuration().as_value()["spec"];
    let config = &spec["providers"]["security"]["config"];
    let expected = |enforce| if enforce { "block" } else { "observe" };
    assert_eq!(config["mode"], expected(scan == Some("enforce")));
    assert_eq!(config["session_dir"]["mode"], expected(mode == "enforce"));
    assert_eq!(config.get("tools").is_some(), scan.is_some());
    if shell.is_some() || all.is_some() {
        assert_eq!(
            config["pii"],
            json!({"input_mode":"observe","output_mode":"mask"})
        );
        let steps = spec["events"]["tool.after"]["steps"].as_array().unwrap();
        let mut masks = steps.iter();
        if let Some(mode) = shell {
            let step = masks.next().unwrap();
            assert_eq!(step["match"]["tools"], json!(["native:qoder:Bash"]));
            assert_eq!(step["assurance"], mode);
        }
        if let Some(mode) = all {
            let step = masks.next().unwrap();
            assert!(step.get("match").is_none());
            assert_eq!(step["assurance"], mode);
        }
        assert!(masks.next().is_none());
    } else {
        assert!(config.get("pii").is_none());
    }
    let before = spec["events"]["tool.before"]["steps"].as_array().unwrap();
    let guard = before
        .iter()
        .find(|s| s["operation"] == "check_session_dir")
        .unwrap();
    assert_eq!(guard["assurance"], mode);
    assert_eq!(
        guard["on_error"],
        if mode == "enforce" { "block" } else { "report" }
    );
    assert!(guard.get("match").is_none());
    assert_eq!(
        guard["effects"],
        if mode == "enforce" {
            json!(["observe", "block"])
        } else {
            json!(["observe"])
        }
    );
    let reply = run(
        json!({"api_version":VERSION,"method":"validate_config","request_id":"v","config":config}),
        Path::new("/unused"),
    );
    assert_eq!(reply["status"], "ok", "{config}");
}

fn prepare_guard(
    policy: &[u8],
    adapter: &str,
    effects: Vec<String>,
) -> Result<Host, aw_host::Error> {
    Host::prepare(
        policy,
        "target",
        AdapterCapabilities {
            adapter: adapter.into(),
            version: "catalog".into(),
            entrypoint: "default-profile".into(),
            events: BTreeMap::from([("tool.before".into(), effects)]),
            post_permission: false,
            failure_actions: Default::default(),
        },
        ProcessContext {
            cwd: std::env::current_dir().unwrap(),
            environment: BTreeMap::new(),
            stderr_bytes: 4096,
        },
        Instant::now() + Duration::from_secs(5),
        &AtomicBool::new(false),
    )
}

#[test]
fn guard_with_daemon_needs_room_for_the_full_provider_description() {
    let manifest = serde_json::from_str(include_str!("../../capabilities.json")).unwrap();
    let binding = deployment(
        &manifest,
        "qoder",
        json!([
            env!("CARGO_BIN_EXE_aw-provider-sec-core"),
            "--transport",
            "daemon",
            "--socket",
            "/run/agent-sec-core/daemon.sock"
        ]),
    );
    let policy = expand(&binding, json!({"session_dir_isolation":"enforce"})).unwrap();
    // The normal example budget is exercised across all profiles below.
    // Reproduce a tight legacy limit without pinning a serialized reply length.
    let mut document = policy.configuration().as_value().clone();
    document["spec"]["providers"]["security"]["max_output_bytes"] = json!(256);
    let Err(aw_host::Error::Preparation(preparation)) = prepare_guard(
        &serde_json::to_vec(&document).unwrap(),
        "qoder",
        vec!["observe".into(), "block".into()],
    ) else {
        panic!("expected preparation to fail before invocation");
    };
    let aw_host::Error::Call(call) = preparation.cause else {
        panic!("expected a Provider call failure");
    };
    assert_eq!(call.record.method, aw_host::Method::Describe);
    assert!(matches!(
        call.failure,
        aw_host::Failure::Transport(aw_exec::Error::OutputLimit {
            stream: aw_exec::Stream::Stdout,
            limit: 256
        })
    ));
}

#[test]
fn every_default_profile_admits_the_offline_guard_and_applies_failure_policy() {
    let manifest = serde_json::from_str(include_str!("../../capabilities.json")).unwrap();
    let profiles = aw_adapter::coverage_cells().unwrap();
    assert_eq!(profiles.len(), aw_adapter::policies().len());
    for (adapter, cells) in profiles {
        let effects = cells["tool.before"]
            .effects
            .iter()
            .map(|e| e.as_str().to_owned())
            .collect::<Vec<_>>();
        for mode in MODES {
            let binary = env!("CARGO_BIN_EXE_aw-provider-sec-core");
            let argv = if mode == "enforce" {
                json!([binary])
            } else {
                json!([binary, "--transport", "daemon"])
            };
            let binding = deployment(&manifest, adapter, argv);
            let policy = expand(&binding, json!({"session_dir_isolation":mode})).unwrap();
            let events = &policy.configuration().as_value()["spec"]["events"];
            assert_eq!(events.as_object().unwrap().len(), 1);
            assert_eq!(events["tool.before"]["steps"].as_array().unwrap().len(), 1);
            let cancelled = AtomicBool::new(false);
            let host = prepare_guard(policy.as_bytes(), adapter, effects.clone())
                .unwrap_or_else(|e| panic!("{adapter} {mode}: {e}"));
            let invoke = |event| {
                host.event(event, Instant::now() + Duration::from_secs(5), &cancelled)
                    .unwrap()
                    .invoke("security.session_dir_isolation.guard-session-dir")
                    .unwrap()
            };
            let mut event = invocation()["event"].clone();
            event["agent"]["adapter"] = json!(adapter);
            event["tool"]["input"] = json!({"workdir":42});
            let failed = invoke(event.clone());
            assert!(failed.result.is_err());
            assert_eq!(
                failed.failure_action,
                Some(if mode == "enforce" {
                    FailureAction::Block
                } else {
                    FailureAction::Report
                })
            );
            event["tool"]["input"] = json!({"path":"../other"});
            let Ok(StepOutput::Provider(outcome)) = invoke(event.clone()).result else {
                panic!("{adapter} {mode}")
            };
            assert_eq!(outcome.requests_block(), mode == "enforce");
            assert_eq!(
                outcome.as_value()["effects"][0]["reason_code"],
                "session_directory_escape"
            );
            for (cmd, escape) in [
                ("wc -c \"John's notes\"", false),
                ("grep -c \"don't\" notes", false),
                ("wc -c /etc/passwd", true),
                ("bash -c \"cat /etc/passwd\"", true),
            ] {
                event["tool"]["name"] = json!("bash");
                event["tool"]["input"] = json!({"command":cmd});
                let Ok(StepOutput::Provider(outcome)) = invoke(event.clone()).result else {
                    panic!("{adapter} {mode} {cmd}")
                };
                assert_eq!(outcome.requests_block(), escape && mode == "enforce");
                assert_eq!(
                    outcome.as_value()["effects"][0]["reason_code"],
                    if escape {
                        "session_directory_escape"
                    } else {
                        "session_directory_pass"
                    }
                );
            }
            event["tool"]["input"] = json!({"command":"bash -c \"cat 'unclosed\""});
            let malformed = invoke(event);
            assert!(malformed.result.is_err());
            assert_eq!(
                malformed.failure_action,
                Some(if mode == "enforce" {
                    FailureAction::Block
                } else {
                    FailureAction::Report
                })
            );
        }
    }
}
