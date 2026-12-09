use aw_config::{AdapterPolicy, Deployment, ShellTool, ShortPolicy};
use aw_package::{Policy, Settings};
use serde_json::{json, Value};
use std::collections::BTreeMap;
use std::fs;
use std::os::unix::fs::{DirBuilderExt, PermissionsExt};

const QODER: AdapterPolicy = AdapterPolicy {
    adapter: "qoder",
    shell_tools: &[ShellTool {
        native_name: "Bash",
        provider_name: "Bash",
        input_pointer: "/command",
    }],
    result_pointers: &[""],
    allow_target_tools: false,
};

fn template(capabilities: Value) -> Value {
    json!({
        "format":1,
        "packages":[],
        "capabilities":capabilities,
        "providers":{
            "security":{
                "protocol":"aw-provider/v1alpha2",
                "transport":{"type":"stdio","location":"agent","argv":["/security"]},
                "timeout_ms":2000,"max_output_bytes":4096,"config":{}
            },
            "tokenless":{
                "protocol":"aw-provider/v1alpha2",
                "transport":{"type":"stdio","location":"agent","argv":["/tokenless"]},
                "timeout_ms":2000,"max_output_bytes":1048576,"config":{}
            }
        },
        "events":{"tool.before":{"enabled":true,"required":true,"steps":[{
            "id":"legacy-rewrite","provider":"tokenless","operation":"pre_tool",
            "effects":["replace_input"],"on_error":"block"
        }]}}
    })
}

fn settings<'a>(
    prefix: &'a std::path::Path,
    config: &'a std::path::Path,
    state: &'a std::path::Path,
    policy: Policy<'a>,
) -> Settings<'a> {
    Settings {
        prefix,
        config,
        state,
        policy,
        qoder: Some(std::path::Path::new("/bin/true")),
        node: None,
        openclaw: None,
    }
}

fn configure(root: &std::path::Path, policy: Policy<'_>) {
    let prefix = root.join("prefix");
    let config = root.join("aw.yaml");
    let state = root.join("state");
    aw_package::configure_short(&settings(&prefix, &config, &state, policy)).unwrap();
}

fn try_configure(root: &std::path::Path, policy: Policy<'_>) -> bool {
    let prefix = root.join("prefix");
    let config = root.join("aw.yaml");
    let state = root.join("state");
    aw_package::configure_short(&settings(&prefix, &config, &state, policy)).is_ok()
}

fn private_root() -> tempfile::TempDir {
    let root = tempfile::tempdir().unwrap();
    fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
    std::fs::DirBuilder::new()
        .mode(0o700)
        .create(root.path().join("prefix"))
        .unwrap();
    root
}

#[test]
fn short_init_writes_four_user_lines_and_a_validated_binding() {
    let root = private_root();
    let policy = Policy::Template {
        definition: template(json!({
            "shell_scan":{"provider":"security","version":"0.2.4"},
            "tool_output_compression":{"provider":"tokenless","version":"0.2.4"}
        })),
        variables: BTreeMap::new(),
    };
    configure(root.path(), policy);
    let bytes = fs::read(root.path().join("aw.yaml")).unwrap();
    assert_eq!(
        bytes,
        include_bytes!("../../../tests/fixtures/aw.v1alpha2.yaml")
    );
    let binding_bytes = fs::read(root.path().join("aw.deployment.json")).unwrap();
    let deployment = Deployment::parse(&binding_bytes).unwrap();
    assert_eq!(
        deployment.as_value()["configuration"]["spec"]["events"],
        json!({})
    );
    let expanded = ShortPolicy::parse(&bytes)
        .unwrap()
        .expand(&deployment, &[QODER])
        .unwrap();
    let value = expanded.configuration().as_value();
    assert_eq!(
        value["spec"]["events"]["tool.after"]["steps"][1]["operation"],
        "post_tool"
    );
    assert!(!serde_json::to_string(value).unwrap().contains("pre_tool"));
}

#[test]
fn short_init_rejects_unlabeled_or_custom_command_policies_without_files() {
    for policy in [
        Policy::Template {
            definition: template(json!({})),
            variables: BTreeMap::new(),
        },
        Policy::Command {
            argv: &["/bin/true".into()],
            effect: "block",
            reason_code: "test",
        },
    ] {
        let root = private_root();
        assert!(!try_configure(root.path(), policy));
        assert!(!root.path().join("aw.yaml").exists());
        assert!(!root.path().join("aw.deployment.json").exists());
    }
}

#[test]
fn short_init_can_create_an_empty_policy_without_providers() {
    let root = private_root();
    configure(root.path(), Policy::None);
    assert_eq!(
        fs::read(root.path().join("aw.yaml")).unwrap(),
        b"apiVersion: aw/v1alpha2\npolicies: {}\n"
    );
    let binding = fs::read(root.path().join("aw.deployment.json")).unwrap();
    assert!(Deployment::parse(&binding).is_ok());
}
