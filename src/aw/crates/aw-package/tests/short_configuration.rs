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
    for (name, source) in [("sec-core", "agent-sec-core"), ("tokenless", "tokenless")] {
        let dest = prefix.join("share/aw/providers").join(name);
        fs::create_dir_all(&dest).unwrap();
        fs::copy(
            std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
                .join("../../../../providers")
                .join(source)
                .join("capabilities.json"),
            dest.join("capabilities.json"),
        )
        .unwrap();
    }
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
fn short_init_writes_provider_selections_and_a_validated_binding() {
    let root = private_root();
    let policy = Policy::Template {
        definition: template(json!({
            "sec-core":{"provider":"security","select":{"shell_scan":"enforce"}},
            "tokenless":{"select":{"tool_output_compression":"best_effort"}}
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
    assert_eq!(deployment.policy_file(), Some("aw.yaml"));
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
        value["spec"]["events"]["tool.after"]["steps"][0]["operation"],
        "post_tool"
    );
    assert!(!serde_json::to_string(value).unwrap().contains("pre_tool"));
}

#[test]
fn config_init_reserves_service_endpoints_before_publication() {
    for configure in [aw_package::configure, aw_package::configure_short] {
        let root = private_root();
        let prefix = root.path().join("prefix");
        let state = root.path().join("state");
        fs::DirBuilder::new().mode(0o700).create(&state).unwrap();

        for name in ["aw.sock", "./io.sock", ".aw.tmp", ".io.tmp"] {
            let config = state.join(name);
            let error = configure(&settings(&prefix, &config, &state, Policy::None)).unwrap_err();
            assert!(error.to_string().contains("reserved"), "{error}");
            assert!(fs::read_dir(&state).unwrap().next().is_none());
        }

        let config = state.join("settings.yaml");
        configure(&settings(&prefix, &config, &state, Policy::None)).unwrap();
        assert!(config.is_file());
    }
}

#[test]
fn short_init_rejects_a_non_utf8_policy_filename_before_publication() {
    use std::os::unix::ffi::OsStrExt;
    let root = private_root();
    let config = root
        .path()
        .join(std::ffi::OsStr::from_bytes(b"aw\xff.yaml"));
    let result = aw_package::configure_short(&settings(
        &root.path().join("prefix"),
        &config,
        &root.path().join("state"),
        Policy::None,
    ));
    assert!(result.unwrap_err().to_string().contains("UTF-8 filename"));
    assert!(!config.exists());
    assert!(!aw_config::default_binding(&config).exists());
}

#[test]
fn short_init_reads_namespaced_provider_data() {
    let root = private_root();
    let data = root.path().join("prefix/share/anolisa/aw/providers");
    let provider = data.join("tokenless");
    fs::create_dir_all(&provider).unwrap();
    fs::write(
        provider.join("capabilities.json"),
        include_bytes!("../../../../../providers/tokenless/capabilities.json"),
    )
    .unwrap();
    let policy = Policy::Template {
        definition: template(
            json!({"tokenless":{"select":{"tool_output_compression":"best_effort"}}}),
        ),
        variables: BTreeMap::from([("CAPABILITIES_DIR".into(), data.display().to_string())]),
    };
    assert!(try_configure(root.path(), policy));
}

#[test]
fn short_init_rejects_an_unlabeled_template_without_writing_files() {
    let root = private_root();
    assert!(!try_configure(
        root.path(),
        Policy::Template {
            definition: template(json!({})),
            variables: BTreeMap::new(),
        }
    ));
    assert!(!root.path().join("aw.yaml").exists());
    assert!(!root.path().join("aw.deployment.json").exists());
}

#[test]
fn short_init_compiles_the_same_local_command_contract() {
    let root = private_root();
    assert!(try_configure(
        root.path(),
        Policy::Command {
            argv: &["/bin/true".into()],
            effect: "block",
            reason_code: "test",
        }
    ));
    let bytes = fs::read(root.path().join("aw.yaml")).unwrap();
    let binding_bytes = fs::read(root.path().join("aw.deployment.json")).unwrap();
    let expanded = ShortPolicy::parse(&bytes)
        .unwrap()
        .expand(&Deployment::parse(&binding_bytes).unwrap(), &[QODER])
        .unwrap();
    let step = &expanded.configuration().as_value()["spec"]["events"]["tool.before"]["steps"][0];
    assert_eq!(step["reason_code"], "test");
    assert_eq!(step["on_error"], "block");
}

#[test]
fn short_init_can_create_an_empty_policy_without_providers() {
    let root = private_root();
    configure(root.path(), Policy::None);
    assert_eq!(
        fs::read(root.path().join("aw.yaml")).unwrap(),
        b"apiVersion: aw/v1alpha2\nproviders: {}\n"
    );
    let binding = fs::read(root.path().join("aw.deployment.json")).unwrap();
    assert!(Deployment::parse(&binding).is_ok());
}
