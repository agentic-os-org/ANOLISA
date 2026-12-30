use aw_config::{AdapterPolicy, Deployment, ShellTool, ShortPolicy, Validator};
use serde_json::{json, Value};

const POLICY: &[u8] = b"apiVersion: aw/v1alpha2\nproviders:\n  reviewer:\n    inspect: enforce\n  summarizer:\n    compact: best_effort\n";
const QODER_TOOLS: &[ShellTool] = &[ShellTool {
    native_name: "Bash",
    provider_name: "Bash",
    input_pointer: "/command",
}];
const QODER: AdapterPolicy = AdapterPolicy {
    adapter: "qoder",
    shell_tools: QODER_TOOLS,
    result_pointers: &["", "/content/0/text", "/llmContent", "/stdout", "/output"],
    allow_target_tools: false,
};
const APPLICATION: AdapterPolicy = AdapterPolicy {
    adapter: "agentscope",
    shell_tools: &[],
    result_pointers: &["/content/0/text"],
    allow_target_tools: true,
};

fn base(adapter: &str) -> Value {
    json!({
        "apiVersion":"aw/v1alpha1",
        "kind":"AWConfiguration",
        "metadata":{"name":"bound-deployment"},
        "spec":{
            "daemon":{"startup":"on_demand","endpoint":"auto","state_dir":"/state"},
            "execution":{"guarantee":"native_hook","default_event_budget_ms":5000},
            "audit":{"enabled":true,"payload":"metadata_only"},
            "agents":{"app":{"adapter":adapter,"argv":["/agent"]}},
            "providers":{
                "reviewer":{
                    "protocol":"aw-provider/v1alpha2",
                    "transport":{"type":"stdio","location":"agent","argv":["/providers/security"]},
                    "timeout_ms":2000,
                    "max_output_bytes":4096,
                    "config":{}
                },
                "summarizer":{
                    "protocol":"aw-provider/v1alpha2",
                    "transport":{"type":"stdio","location":"agent","argv":["/providers/summarizer"]},
                    "timeout_ms":2000,
                    "max_output_bytes":1048576,
                    "config":{}
                }
            },
            "events":{}
        }
    })
}

fn deployment(configuration: Value) -> Value {
    json!({
        "apiVersion":"aw-deployment/v1alpha1",
        "configuration":configuration,
        "capabilities":{
            "reviewer":{"apiVersion":"aw-provider-capabilities/v1alpha1","version":"1","capabilities":{"inspect":{"modes":["enforce","best_effort"],"tool_class":"shell","bindings":[{"id":"inspect","event":"tool.before","operation":"inspect_call","effects":["observe","block"]}],"config":{"commands":{"$shell_tools":{"at":"$input_pointer"}}}}}},
            "summarizer":{"apiVersion":"aw-provider-capabilities/v1alpha1","version":"2","config":{"quality":42},"capabilities":{"compact":{"modes":["best_effort"],"tool_class":"all","bindings":[{"id":"compact","event":"tool.after","operation":"summarize","effects":["replace_result"]}]}}}
        }
    })
}

fn parse_deployment(value: Value) -> Deployment {
    Deployment::parse(&serde_json::to_vec(&value).unwrap()).unwrap()
}

#[test]
fn default_binding_uses_the_policy_stem() {
    use std::path::Path;
    for (policy, binding) in [
        ("aw.yaml", "aw.deployment.json"),
        ("combined.yaml", "combined.deployment.json"),
        ("aw.yml", "aw.deployment.json"),
        ("aw.json", "aw.deployment.json"),
        ("aw", "aw.deployment.json"),
        (".yaml", ".yaml.deployment.json"),
        ("aw.local.yaml", "aw.local.deployment.json"),
        ("aw.", "aw.deployment.json"),
    ] {
        let parent = Path::new("policies");
        assert_eq!(
            aw_config::default_binding(&parent.join(policy)),
            parent.join(binding)
        );
    }
}

#[test]
fn deployment_accepts_an_optional_policy_filename_only() {
    let mut value = deployment(base("qoder"));
    assert_eq!(parse_deployment(value.clone()).policy_file(), None);
    value["policy_file"] = json!("aw.yaml");
    assert_eq!(
        parse_deployment(value.clone()).policy_file(),
        Some("aw.yaml")
    );
    for invalid in [
        json!(""),
        json!("a/b"),
        json!("a\0b"),
        json!("a".repeat(256)),
        Value::Null,
    ] {
        value["policy_file"] = invalid;
        assert!(Deployment::parse(&serde_json::to_vec(&value).unwrap()).is_err());
    }
}

#[test]
fn independent_provider_manifests_compile_without_core_knowledge() {
    let policy = ShortPolicy::parse(POLICY).unwrap();
    let expanded = policy
        .expand(&parse_deployment(deployment(base("qoder"))), &[QODER])
        .unwrap();
    let spec = &expanded.configuration().as_value()["spec"];
    let before = &spec["events"]["tool.before"];
    let after = &spec["events"]["tool.after"];
    assert_eq!(before["required"], true);
    assert_eq!(before["steps"][0]["operation"], "inspect_call");
    assert_eq!(
        before["steps"][0]["match"]["tools"],
        json!(["native:qoder:Bash"])
    );
    assert_eq!(after["required"], false);
    assert_eq!(after["steps"].as_array().unwrap().len(), 1);
    assert_eq!(after["steps"][0]["operation"], "summarize");
    assert_eq!(after["steps"][0]["assurance"], "best_effort");
    assert_eq!(
        spec["providers"]["reviewer"]["config"],
        json!({"commands":{"Bash":{"at":"/command"}}})
    );
    assert_eq!(
        spec["providers"]["summarizer"]["config"],
        json!({"quality":42})
    );
    let again = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&parse_deployment(deployment(base("qoder"))), &[QODER])
        .unwrap();
    assert_eq!(expanded.as_bytes(), again.as_bytes());
    assert_eq!(expanded.mapping_sha256(), again.mapping_sha256());
    Validator::new()
        .unwrap()
        .parse(expanded.as_bytes())
        .unwrap();
}

#[test]
fn unknown_fields_modes_and_duplicate_keys_are_rejected() {
    for input in [
        "apiVersion: aw/v1alpha2\nproviders: {}\nunknown: true\n",
        "apiVersion: aw/v1alpha2\nproviders:\n  reviewer: {inspect: enabled}\n",
        "apiVersion: aw/v1alpha2\nproviders:\n  reviewer: enforce\n",
        "apiVersion: aw/v1alpha2\n",
        "apiVersion: aw/v1alpha1\nproviders: {}\n",
        "apiVersion: aw/v1alpha2\nproviders: {}\nproviders: {}\n",
    ] {
        assert!(ShortPolicy::parse(input.as_bytes()).is_err(), "{input}");
    }
}

#[test]
fn empty_policy_produces_an_empty_event_set_without_provider_work() {
    let policy = ShortPolicy::parse(b"apiVersion: aw/v1alpha2\nproviders: {}\n").unwrap();
    let expanded = policy
        .expand(&parse_deployment(deployment(base("qoder"))), &[])
        .unwrap();
    assert_eq!(
        expanded.configuration().as_value()["spec"]["events"],
        json!({})
    );
    let document = expanded.configuration().as_value();
    assert!(aw_config::requirements::explicit_hooks(document));
    assert_eq!(
        aw_config::requirements::startup_tool_policy(document, &[]),
        Some(json!({}))
    );
    assert_eq!(
        aw_config::requirements::startup_tool_policy(&base("qoder"), &[]),
        None
    );
    assert!(expanded.provider_versions().is_empty());
    assert_eq!(expanded.mapping_sha256().len(), 64);
}

#[test]
fn application_bound_tool_with_nested_input_reuses_the_generic_compiler() {
    let mut bound = deployment(base("agentscope"));
    bound["targets"] = json!({
        "app":{"shell_tools":[{
            "native_name":"run.remote",
            "provider_name":"run.remote",
            "input_pointer":"/meta/command"
        }]}
    });
    let expanded = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&parse_deployment(bound), &[APPLICATION])
        .unwrap();
    let value = expanded.configuration().as_value();
    assert_eq!(
        value["spec"]["providers"]["reviewer"]["config"]["commands"],
        json!({"run.remote":{"at":"/meta/command"}})
    );
    assert_eq!(
        value["spec"]["events"]["tool.before"]["steps"][0]["match"]["tools"],
        json!(["native:agentscope:run.remote"])
    );
}

#[test]
fn missing_bindings_unauthorized_overrides_and_pointer_conflicts_fail() {
    let mut missing = deployment(base("qoder"));
    missing["capabilities"]
        .as_object_mut()
        .unwrap()
        .remove("reviewer");
    let error = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&parse_deployment(missing), &[QODER])
        .err()
        .unwrap();
    assert!(error.to_string().contains("missing Provider manifest"));

    let mut unauthorized = deployment(base("qoder"));
    unauthorized["targets"] = json!({"app":{"shell_tools":[{
        "native_name":"Bash","provider_name":"Bash","input_pointer":"/other"
    }]}});
    let error = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&parse_deployment(unauthorized), &[QODER])
        .err()
        .unwrap();
    assert!(error.to_string().contains("does not accept"));

    let mut conflict = base("agentscope");
    conflict["spec"]["agents"]["second"] = json!({"adapter":"agentscope","argv":["/agent-two"]});
    let mut conflict = deployment(conflict);
    conflict["targets"] = json!({
        "app":{"shell_tools":[{"native_name":"shell","provider_name":"shell","input_pointer":"/one"}]},
        "second":{"shell_tools":[{"native_name":"shell","provider_name":"shell","input_pointer":"/two"}]}
    });
    let conflict = parse_deployment(conflict);
    let command = ShortPolicy::parse(br#"{
        "apiVersion":"aw/v1alpha2", "providers":{},
        "hooks":{"tool.before":[{"id":"local","command":["/bin/check"],"tools":["shell"],"mode":"best_effort"}]}
    }"#).unwrap();
    let expanded = command.expand(&conflict, &[APPLICATION]).unwrap();
    let steps = &expanded.configuration().as_value()["spec"]["events"]["tool.before"]["steps"];
    assert_eq!(
        steps[0]["match"]["tools"],
        json!(["native:agentscope:shell"])
    );

    let error = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&conflict, &[APPLICATION])
        .err()
        .unwrap();
    assert!(error.to_string().contains("conflicting command pointers"));
}

#[test]
fn unused_target_shell_tools_still_require_adapter_permission() -> Result<(), aw_config::Error> {
    let with_tools = |adapter: AdapterPolicy| {
        let mut bound = deployment(base(adapter.adapter));
        bound["targets"] = json!({"app":{"shell_tools":[{
            "native_name":"Bash","provider_name":"Bash","input_pointer":"/command"
        }]}});
        parse_deployment(bound)
    };
    let denied = with_tools(QODER);
    let allowed = with_tools(APPLICATION);
    for selection in ["{summarizer: {compact: best_effort}}", "{}"] {
        let source = format!("apiVersion: aw/v1alpha2\nproviders: {selection}");
        let policy = ShortPolicy::parse(source.as_bytes())?;
        policy.expand(&parse_deployment(deployment(base(QODER.adapter))), &[QODER])?;
        assert!(matches!(
            policy.expand(&denied, &[QODER]),
            Err(aw_config::Error::Deployment { path, reason })
                if path == "/targets/app/shell_tools"
                    && reason == "this Adapter does not accept application-supplied Shell mappings"
        ));

        let unbound = parse_deployment(deployment(base(APPLICATION.adapter)));
        let unbound = policy.expand(&unbound, &[APPLICATION])?;
        let expanded = policy.expand(&allowed, &[APPLICATION])?;
        assert_eq!(expanded.mapping_sha256(), unbound.mapping_sha256());
        assert!(matches!(
            policy.expand(&allowed, &[]),
            Err(aw_config::Error::Deployment { path, .. })
                if path == "/configuration/spec/agents/app/adapter"
        ));
    }
    Ok(())
}

#[test]
fn deployment_rejects_custom_events_and_unknown_targets() {
    let mut custom = base("qoder");
    custom["spec"]["events"]["tool.before"] = json!({
        "enabled":true,"required":true,"steps":[]
    });
    assert!(Deployment::parse(&serde_json::to_vec(&deployment(custom)).unwrap()).is_err());

    let mut unknown = deployment(base("qoder"));
    unknown["targets"] = json!({"missing":{"shell_tools":[{
        "native_name":"Bash","provider_name":"Bash","input_pointer":"/command"
    }]}});
    assert!(Deployment::parse(&serde_json::to_vec(&unknown).unwrap()).is_err());
}

#[test]
fn application_shell_bindings_require_an_exact_reported_name() -> Result<(), aw_config::Error> {
    let sdk = AdapterPolicy {
        adapter: "sdk",
        ..APPLICATION
    };
    for (native, provider) in [("run", "bash"), ("*", "*"), (" ", " ")] {
        let mut bound = deployment(base("sdk"));
        bound["targets"] = json!({"app":{"shell_tools":[{
            "native_name":native,"provider_name":provider,"input_pointer":"/command"
        }]}});
        let bound = parse_deployment(bound);
        for source in [POLICY, b"apiVersion: aw/v1alpha2\nproviders: {}"] {
            let policy = ShortPolicy::parse(source)?;
            assert!(matches!(
                policy.expand(&bound, &[sdk]),
                Err(aw_config::Error::Deployment { path, .. }) if path == "/targets/app/shell_tools/0"
            ));
        }
    }
    Ok(())
}

#[test]
fn target_shell_command_paths_are_json_pointers() {
    for (pointer, valid) in [
        ("/args/run~1name~0", true),
        ("command", false),
        ("/bad~2", false),
    ] {
        let mut bound = deployment(base("sdk"));
        bound["targets"] = json!({"app":{"shell_tools":[{
            "native_name":"run","provider_name":"run","input_pointer":pointer
        }]}});
        assert_eq!(
            Deployment::parse(&serde_json::to_vec(&bound).unwrap()).is_ok(),
            valid
        );
    }
}

#[test]
fn capabilities_bind_only_their_declared_events_and_modes() {
    let deploy = parse_deployment(deployment(base("qoder")));
    for (selection, event, required) in [
        ("reviewer: {inspect: enforce}", "tool.before", true),
        ("reviewer: {inspect: best_effort}", "tool.before", false),
        ("summarizer: {compact: best_effort}", "tool.after", false),
    ] {
        let source = format!("apiVersion: aw/v1alpha2\nproviders: {{{selection}}}\n");
        let expanded = ShortPolicy::parse(source.as_bytes())
            .unwrap()
            .expand(&deploy, &[QODER])
            .unwrap();
        let events = &expanded.configuration().as_value()["spec"]["events"];
        assert_eq!(events.as_object().unwrap().len(), 1);
        assert_eq!(events[event]["required"], required);
    }
    let invalid = b"apiVersion: aw/v1alpha2\nproviders: {summarizer: {compact: enforce}}";
    assert!(ShortPolicy::parse(invalid)
        .unwrap()
        .expand(&deploy, &[QODER])
        .is_err());
}

#[test]
fn only_command_hooks_accept_a_bounded_timeout_and_decision_replies() -> Result<(), aw_config::Error>
{
    let deploy = parse_deployment(deployment(base("qoder")));
    let mut policy = json!({
        "apiVersion":"aw/v1alpha2", "providers":{},
        "hooks":{"tool.before":[{"id":"local","command":["/bin/check"],"mode":"enforce"}]}
    });
    for timeout in [None, Some(1), Some(55000)] {
        if let Some(ms) = timeout {
            policy["hooks"]["tool.before"][0]["timeout_ms"] = json!(ms);
        }
        let expanded =
            ShortPolicy::parse(&serde_json::to_vec(&policy)?)?.expand(&deploy, &[QODER])?;
        let command =
            &expanded.configuration().as_value()["spec"]["providers"]["hook-tool.before-0"];
        assert_eq!(command["timeout_ms"], timeout.unwrap_or(1000));
        assert_eq!(command["max_output_bytes"], 32);
        assert!(command.get("reply").is_none());
    }
    policy["hooks"]["tool.before"][0]["reply"] = json!("decision");
    let expanded = ShortPolicy::parse(&serde_json::to_vec(&policy)?)?.expand(&deploy, &[QODER])?;
    let command = &expanded.configuration().as_value()["spec"]["providers"]["hook-tool.before-0"];
    assert_eq!(command["reply"], "decision");
    assert_eq!(command["max_output_bytes"], 65536);
    let validator = Validator::new()?;
    for protocol in ["aw-provider/v1alpha2", "native-hook/v1alpha1"] {
        let mut config = base("qoder");
        let provider = &mut config["spec"]["providers"]["reviewer"];
        provider["protocol"] = json!(protocol);
        provider["reply"] = json!("decision");
        assert!(validator.parse(&serde_json::to_vec(&config)?).is_err());
    }
    for invalid in [json!(0), json!(55001), json!(1.5), json!("1"), Value::Null] {
        policy["hooks"]["tool.before"][0]["timeout_ms"] = invalid;
        assert!(ShortPolicy::parse(&serde_json::to_vec(&policy)?).is_err());
    }
    policy["hooks"]["tool.before"][0]["timeout_ms"] = json!(1000);
    policy["hooks"]["tool.before"][0]["reply"] = json!("unknown");
    assert!(ShortPolicy::parse(&serde_json::to_vec(&policy)?).is_err());
    for (key, value) in [("timeout_ms", json!(1000)), ("reply", json!("decision"))] {
        policy["hooks"]["tool.before"][0] = json!({
            "id":"bound", "provider":"reviewer", "operation":"inspect_call",
            "mode":"enforce", (key):value
        });
        assert!(ShortPolicy::parse(&serde_json::to_vec(&policy)?).is_err());
    }
    Ok(())
}

#[test]
fn command_reason_codes_survive_expansion() -> Result<(), aw_config::Error> {
    let deploy = parse_deployment(deployment(base("qoder")));
    let validator = Validator::new()?;
    let mut policy = json!({
        "apiVersion":"aw/v1alpha2", "providers":{},
        "hooks":{"tool.before":[{"id":"local","command":["/bin/check"],"mode":"enforce"}]}
    });
    for code in ["-x", "_x", ".x", "-", &"x".repeat(128)] {
        policy["hooks"]["tool.before"][0]["reason_code"] = json!(code);
        let expanded =
            ShortPolicy::parse(&serde_json::to_vec(&policy)?)?.expand(&deploy, &[QODER])?;
        let config = validator.parse(expanded.as_bytes())?;
        let step = &config.as_value()["spec"]["events"]["tool.before"]["steps"][0];
        assert_eq!(step["reason_code"], code);
    }
    for code in ["", "a b", "a/b", "é", "x\n", &"x".repeat(129)] {
        policy["hooks"]["tool.before"][0]["reason_code"] = json!(code);
        assert!(
            ShortPolicy::parse(&serde_json::to_vec(&policy)?).is_err(),
            "{code:?}"
        );
    }
    Ok(())
}

#[test]
fn command_and_provider_hooks_compose_in_delivery_order() {
    let deploy = parse_deployment(deployment(base("qoder")));
    let source = [
        POLICY,
        br#"hooks:
  tool.before:
    - {id: local, command: [/bin/check, --quiet], tools: [shell], mode: enforce}
    - {id: log, provider: reviewer, operation: inspect_call, tools: [native:qoder:Read], mode: best_effort}
  tool.after:
    - {id: sample, command: [/bin/sample], effect: observe, tools: ["*"], mode: best_effort}
"#,
    ]
    .concat();
    let expanded = ShortPolicy::parse(&source)
        .unwrap()
        .expand(&deploy, &[QODER])
        .unwrap();
    let spec = &expanded.configuration().as_value()["spec"];
    let ids = |event: &str| {
        spec["events"][event]["steps"]
            .as_array()
            .unwrap()
            .iter()
            .map(|step| step["id"].as_str().unwrap())
            .collect::<Vec<_>>()
    };
    assert_eq!(
        ids("tool.before"),
        ["reviewer.inspect.inspect", "local", "log"]
    );
    assert_eq!(ids("tool.after"), ["sample", "summarizer.compact.compact"]);
    let local = &spec["events"]["tool.before"]["steps"][1];
    assert_eq!(local["reason_code"], "local");
    assert_eq!(local["effects"], json!(["block"]));
    assert_eq!(
        spec["providers"][local["provider"].as_str().unwrap()]["transport"]["argv"],
        json!(["/bin/check", "--quiet"])
    );
    let chained = [
        POLICY,
        br#"hooks:
  tool.after:
    - {id: another, provider: reviewer, operation: second, effects: [replace_result], mode: enforce}
"#,
    ]
    .concat();
    let expanded = ShortPolicy::parse(&chained)
        .unwrap()
        .expand(&deploy, &[QODER])
        .unwrap();
    let steps = &expanded.configuration().as_value()["spec"]["events"]["tool.after"]["steps"];
    assert_eq!(steps[0]["id"], "summarizer.compact.compact");
    assert_eq!(steps[1]["id"], "another");
}

#[test]
fn independent_manifests_can_share_local_ids_and_dotted_names() {
    let mut bound = deployment(base("qoder"));
    let mut selection = json!({});
    for (provider, capability, version) in [("a.b", "c", "1"), ("a", "b.c", "2")] {
        bound["configuration"]["spec"]["providers"][provider] =
            bound["configuration"]["spec"]["providers"]["reviewer"].clone();
        let cap = bound["capabilities"]["reviewer"]["capabilities"]["inspect"].clone();
        bound["capabilities"][provider] = json!({
            "apiVersion":"aw-provider-capabilities/v1alpha1",
            "version":version, "capabilities":{(capability):cap}
        });
        selection[provider] = json!({(capability):"enforce"});
    }
    let policy = json!({"apiVersion":"aw/v1alpha2","providers":selection});
    let expanded = ShortPolicy::parse(&serde_json::to_vec(&policy).unwrap())
        .unwrap()
        .expand(&parse_deployment(bound), &[QODER])
        .unwrap();
    assert_eq!(
        json!(expanded.provider_versions()),
        json!({"a.b":"1","a":"2"})
    );
    let steps = &expanded.configuration().as_value()["spec"]["events"]["tool.before"]["steps"];
    assert_eq!(steps.as_array().unwrap().len(), 2);
    assert_ne!(steps[0]["id"], steps[1]["id"]);
}

#[test]
fn all_tool_capability_loads_shell_mappings_only_for_a_template() {
    let policy = ShortPolicy::parse(
        b"apiVersion: aw/v1alpha2\nproviders: {summarizer: {compact: best_effort}}",
    )
    .unwrap();
    let sdk = AdapterPolicy {
        adapter: "sdk",
        ..APPLICATION
    };
    policy
        .expand(&parse_deployment(deployment(base("sdk"))), &[sdk])
        .unwrap();

    let mut bound = deployment(base("qoder"));
    bound["capabilities"]["summarizer"]["config"]["commands"] =
        json!({"$shell_tools":{"at":"$input_pointer"}});
    let expanded = policy.expand(&parse_deployment(bound), &[QODER]).unwrap();
    let spec = &expanded.configuration().as_value()["spec"];
    assert_eq!(
        spec["providers"]["summarizer"]["config"]["commands"],
        json!({"Bash":{"at":"/command"}})
    );
    assert!(spec["events"]["tool.after"]["steps"][0]
        .get("match")
        .is_none());
}

#[test]
fn inactive_or_overridden_defaults_do_not_require_shell_bindings() {
    let sdk = AdapterPolicy {
        adapter: "sdk",
        ..APPLICATION
    };
    let mut bound = deployment(base("sdk"));
    let manifest = &mut bound["capabilities"]["summarizer"];
    manifest["config"]["commands"] = json!({"$shell_tools":{"at":"$input_pointer"}});
    manifest["capabilities"]["compact"]["config"] = json!({"commands":{}});
    let bound = parse_deployment(bound);

    for (selection, expected) in [
        ("{}", json!({})),
        (
            "{compact: best_effort}",
            json!({"quality":42, "commands":{}}),
        ),
    ] {
        let source = format!("apiVersion: aw/v1alpha2\nproviders: {{summarizer: {selection}}}");
        let expanded = ShortPolicy::parse(source.as_bytes())
            .unwrap()
            .expand(&bound, &[sdk])
            .unwrap();
        assert_eq!(
            expanded.configuration().as_value()["spec"]["providers"]["summarizer"]["config"],
            expected
        );
    }
}

#[test]
fn result_writers_follow_yaml_and_json_order_with_one_shared_budget() {
    let mut bound = deployment(base("qoder"));
    let mut cap = bound["capabilities"]["summarizer"]["capabilities"]["compact"].clone();
    cap["modes"] = json!(["enforce", "best_effort"]);
    bound["capabilities"]["reviewer"]["capabilities"] = json!({"z": cap, "a": cap});
    let deploy = parse_deployment(bound.clone());
    for (source, expected, budget) in [
        (
            r#"apiVersion: aw/v1alpha2
providers:
  summarizer: {compact: best_effort}
  reviewer: {z: best_effort, a: enforce}
hooks:
  tool.after:
    - {id: z, provider: reviewer, operation: last, effects: [replace_result], mode: best_effort}
    - {id: a, provider: reviewer, operation: last, effects: [replace_result], mode: enforce}
    - {id: observe, command: [/bin/check], timeout_ms: 1250, mode: best_effort}
"#,
            vec![
                "observe",
                "summarizer.compact.compact",
                "reviewer.z.compact",
                "reviewer.a.compact",
                "z",
                "a",
            ],
            11250,
        ),
        (
            r#"{"apiVersion":"aw/v1alpha2","providers":{"summarizer":{"compact":"best_effort"},"reviewer":{"z":"best_effort","a":"enforce"}}}"#,
            vec![
                "summarizer.compact.compact",
                "reviewer.z.compact",
                "reviewer.a.compact",
            ],
            6000,
        ),
        (
            r#"{"apiVersion":"aw/v1alpha2","providers":{"reviewer":{"a":"enforce","z":"best_effort"},"summarizer":{"compact":"best_effort"}}}"#,
            vec![
                "reviewer.a.compact",
                "reviewer.z.compact",
                "summarizer.compact.compact",
            ],
            6000,
        ),
    ] {
        let policy = ShortPolicy::parse(source.as_bytes()).unwrap();
        let expanded = policy.expand(&deploy, &[QODER]).unwrap();
        let after = &expanded.configuration().as_value()["spec"]["events"]["tool.after"];
        let ids: Vec<_> = after["steps"]
            .as_array()
            .unwrap()
            .iter()
            .map(|s| s["id"].as_str().unwrap())
            .collect();
        assert_eq!(ids, expected);
        assert_eq!(after["budget_ms"], budget);
    }
    let policy = ShortPolicy::parse(
        b"apiVersion: aw/v1alpha2\nproviders: {reviewer: {z: enforce, a: enforce}}",
    )
    .unwrap();
    for (timeout, expected) in [(2500., None), (2501., Some(5002)), (40000., Some(55000))] {
        bound["configuration"]["spec"]["providers"]["reviewer"]["timeout_ms"] = json!(timeout);
        let expanded = policy
            .expand(&parse_deployment(bound.clone()), &[QODER])
            .unwrap();
        let after = &expanded.configuration().as_value()["spec"]["events"]["tool.after"];
        assert_eq!(after.get("budget_ms"), expected.map(|v| json!(v)).as_ref());
    }
}
