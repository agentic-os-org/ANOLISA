use aw_config::{AdapterPolicy, Deployment, ShellTool, ShortPolicy, Validator};
use serde_json::{json, Value};

const POLICY: &[u8] = include_bytes!("../../../tests/fixtures/aw.v1alpha2.yaml");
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
                "security":{
                    "protocol":"aw-provider/v1alpha2",
                    "transport":{"type":"stdio","location":"agent","argv":["/providers/security"]},
                    "timeout_ms":2000,
                    "max_output_bytes":4096,
                    "config":{}
                },
                "optimizer":{
                    "protocol":"aw-provider/v1alpha2",
                    "transport":{"type":"stdio","location":"agent","argv":["/providers/tokenless"]},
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
            "shell_scan":{"provider":"security","version":"0.2.4"},
            "tool_output_compression":{"provider":"optimizer","version":"0.2.4"}
        }
    })
}

fn parse_deployment(value: Value) -> Deployment {
    Deployment::parse(&serde_json::to_vec(&value).unwrap()).unwrap()
}

#[test]
fn four_user_lines_compile_to_the_existing_fail_closed_execution_contract() {
    let policy = ShortPolicy::parse(POLICY).unwrap();
    assert_eq!(
        policy.source_sha256(),
        "aef5bb405bf2bb261715c40dc183704ec0b1f4f0c5f63f601d4419be9a152ef8"
    );
    let expanded = policy
        .expand(&parse_deployment(deployment(base("qoder"))), &[QODER])
        .unwrap();
    let value = expanded.configuration().as_value();
    assert_eq!(value["apiVersion"], "aw/v1alpha1");
    assert_eq!(
        value["spec"]["events"]["tool.before"],
        json!({
            "enabled":true,
            "required":true,
            "steps":[{
                "id":"shell-scan",
                "match":{"tools":["native:qoder:Bash"]},
                "provider":"security",
                "operation":"scan_code",
                "effects":["observe","block"],
                "on_error":"block"
            }]
        })
    );
    assert_eq!(
        value["spec"]["events"]["tool.after"]["steps"],
        json!([
            {
                "id":"shell-observe",
                "match":{"tools":["native:qoder:Bash"]},
                "provider":"security",
                "operation":"observe_tool",
                "effects":["observe"],
                "on_error":"report"
            },
            {
                "id":"compress-output",
                "provider":"optimizer",
                "operation":"post_tool",
                "effects":["replace_result"],
                "on_error":"report"
            }
        ])
    );
    assert_eq!(
        value["spec"]["providers"]["security"]["config"]["tools"],
        json!({"Bash":{"language":"bash","input_pointer":"/command"}})
    );
    assert_eq!(
        value["spec"]["providers"]["optimizer"]["config"],
        json!({"version":1, "best_effort":true})
    );
    assert!(!serde_json::to_string(value).unwrap().contains("pre_tool"));
    assert_eq!(expanded.provider_versions()["shell_scan"], "0.2.4");
    assert_eq!(expanded.effective_revision().len(), 64);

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
        "apiVersion: aw/v1alpha2\npolicies: {}\nunknown: true\n",
        "apiVersion: aw/v1alpha2\npolicies:\n  shell_scan: enabled\n",
        "apiVersion: aw/v1alpha2\npolicies:\n  shell_scann: enforce\n",
        "apiVersion: aw/v1alpha2\n",
        "apiVersion: aw/v1alpha1\npolicies: {}\n",
        "apiVersion: aw/v1alpha2\npolicies: {}\npolicies: {}\n",
    ] {
        assert!(ShortPolicy::parse(input.as_bytes()).is_err(), "{input}");
    }
}

#[test]
fn empty_policy_produces_an_empty_event_set_without_provider_work() {
    let policy = ShortPolicy::parse(b"apiVersion: aw/v1alpha2\npolicies: {}\n").unwrap();
    let expanded = policy
        .expand(&parse_deployment(deployment(base("qoder"))), &[])
        .unwrap();
    assert_eq!(
        expanded.configuration().as_value()["spec"]["events"],
        json!({})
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
        value["spec"]["providers"]["security"]["config"]["tools"],
        json!({"run.remote":{"language":"bash","input_pointer":"/meta/command"}})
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
        .remove("shell_scan");
    let error = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&parse_deployment(missing), &[QODER])
        .err()
        .unwrap();
    assert!(error.to_string().contains("install and bind"));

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
    let error = ShortPolicy::parse(POLICY)
        .unwrap()
        .expand(&parse_deployment(conflict), &[APPLICATION])
        .err()
        .unwrap();
    assert!(error.to_string().contains("conflicting command pointers"));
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
fn application_shell_bindings_require_an_exact_reported_name() {
    let sdk = AdapterPolicy {
        adapter: "sdk",
        ..APPLICATION
    };
    for (native, provider) in [("run", "bash"), ("*", "*"), (" ", " ")] {
        let mut bound = deployment(base("sdk"));
        bound["targets"] = json!({"app":{"shell_tools":[{
            "native_name":native,"provider_name":provider,"input_pointer":"/command"
        }]}});
        let error = ShortPolicy::parse(POLICY)
            .unwrap()
            .expand(&parse_deployment(bound), &[sdk])
            .err()
            .unwrap();
        assert!(error.to_string().contains("/targets/app/shell_tools/0"));
    }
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
