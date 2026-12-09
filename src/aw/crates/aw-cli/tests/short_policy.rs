use serde_json::{json, Value};
use sha2::Digest;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

fn run(args: &[String]) -> Output {
    let output = Command::new(env!("CARGO_BIN_EXE_aw"))
        .args(args)
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "aw {:?}\nstdout: {}\nstderr: {}",
        args,
        String::from_utf8_lossy(&output.stdout),
        String::from_utf8_lossy(&output.stderr)
    );
    output
}

fn text(value: &str) -> String {
    value.to_owned()
}

fn template() -> PathBuf {
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../../distribution/packaging/aw/templates/sec-core-tokenless.json")
}

fn initialize(root: &Path, short: bool) -> PathBuf {
    fs::set_permissions(root, fs::Permissions::from_mode(0o700)).unwrap();
    let prefix = root.join("prefix");
    fs::create_dir(&prefix).unwrap();
    let config = root.join("aw.yaml");
    let template = template();
    let mut args = vec![
        text("config"),
        text("init"),
        text("--prefix"),
        prefix.to_string_lossy().into_owned(),
        text("--config"),
        config.to_string_lossy().into_owned(),
        text("--state-dir"),
        root.join("state").to_string_lossy().into_owned(),
        text("--qoder"),
        text("/bin/true"),
    ];
    if !short {
        args.extend([
            text("--node"),
            text("/bin/true"),
            text("--openclaw"),
            text("/bin/true"),
        ]);
    }
    args.extend([
        text("--template"),
        template.to_string_lossy().into_owned(),
        text("--template-var"),
        format!("PROVIDERS_DIR={}", prefix.join("libexec").display()),
        text("--template-var"),
        text("SEC_CORE_CLI=/bin/true"),
        text("--template-var"),
        text("TOKENLESS_CLI=/bin/true"),
        text("--template-var"),
        format!("SOCKET={}", root.join("sec.sock").display()),
    ]);
    if short {
        args.push(text("--short"));
    }
    run(&args);
    config
}

fn validate(config: &Path) -> Value {
    let output = run(&[
        text("config"),
        text("validate"),
        text("--config"),
        config.to_string_lossy().into_owned(),
        text("--json"),
    ]);
    serde_json::from_slice(&output.stdout).unwrap()
}

#[test]
fn four_line_policy_runs_through_init_validate_show_and_descriptor() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), true);
    assert_eq!(
        fs::read(&config).unwrap(),
        include_bytes!("../../../tests/fixtures/aw.v1alpha2.yaml")
    );
    let binding = root.path().join("aw.deployment.json");
    let checked = validate(&config);
    let result = &checked["result"];
    assert_eq!(
        result["policy_source_sha256"],
        "aef5bb405bf2bb261715c40dc183704ec0b1f4f0c5f63f601d4419be9a152ef8"
    );
    assert_eq!(result["provider_versions"]["shell_scan"], "0.2.4");
    assert_eq!(
        result["provider_versions"]["tool_output_compression"],
        "0.2.4"
    );
    assert_eq!(result["config_revision"].as_str().unwrap().len(), 64);

    let output = run(&[
        text("config"),
        text("show"),
        text("--config"),
        config.to_string_lossy().into_owned(),
        text("--agent"),
        text("qoder"),
    ]);
    let view: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(view["target"], "qoder");
    assert_eq!(view["effective_revision"], result["config_revision"]);
    let before = view["hooks"]
        .as_array()
        .unwrap()
        .iter()
        .find(|hook| hook["event"] == "tool.before")
        .unwrap();
    assert_eq!(
        before["steps"][0]["effective_tools"],
        json!(["native:qoder:Bash"])
    );

    let source = root.path().join("source.json");
    fs::write(
        &source,
        serde_json::to_vec(&json!({
            "version":"aw-source-capability/v1alpha1",
            "source_id":"qoder-native",
            "kind":"native",
            "adapter":"qoder",
            "contract":"1.1.64",
            "entrypoint":"print",
            "hooks":{
                "tool.before":{"mode":"control","effects":["observe","block"],"failure_actions":["report","block"]},
                "tool.after":{"mode":"control","effects":["observe","replace_result"],"failure_actions":["report"]}
            }
        }))
        .unwrap(),
    )
    .unwrap();
    let output = run(&[
        text("plan"),
        text("--config"),
        config.to_string_lossy().into_owned(),
        text("--agent"),
        text("qoder"),
        text("--source"),
        source.to_string_lossy().into_owned(),
    ]);
    let plan: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(plan["hook_plan"]["adapter"], "qoder");
    assert_eq!(plan["hook_plan"]["coverage"]["gaps"], json!([]));

    let mut binding_value: Value = serde_json::from_slice(&fs::read(&binding).unwrap()).unwrap();
    binding_value["configuration"]["spec"]["agents"]["qoder-sdk"] =
        json!({"adapter":"qoder-sdk","argv":["/bin/true"]});
    fs::write(&binding, serde_json::to_vec_pretty(&binding_value).unwrap()).unwrap();
    let checked = validate(&config);
    let effective = root.path().join("effective.json");
    let output = run(&[
        text("config"),
        text("descriptor"),
        text("--config"),
        config.to_string_lossy().into_owned(),
        text("--agent"),
        text("qoder-sdk"),
        text("--profile"),
        text("qoder-public-hooks"),
        text("--write-config"),
        effective.to_string_lossy().into_owned(),
    ]);
    let descriptor: Value = serde_json::from_slice(&output.stdout).unwrap();
    assert_eq!(descriptor["target"], "qoder-sdk");
    assert_eq!(
        descriptor["configuration_sha256"],
        checked["result"]["config_revision"]
    );
    assert_eq!(descriptor["profile"]["adapter"], "qoder-sdk");
    let effective_bytes = fs::read(&effective).unwrap();
    assert_eq!(
        format!("{:x}", sha2::Sha256::digest(&effective_bytes)),
        descriptor["configuration_sha256"]
    );
    assert_eq!(
        validate(&effective)["result"]["config_revision"],
        descriptor["configuration_sha256"]
    );
}

#[test]
fn unbound_short_policy_validates_only_the_user_document() {
    let root = tempfile::tempdir().unwrap();
    let config = root.path().join("aw.yaml");
    fs::write(
        &config,
        include_bytes!("../../../tests/fixtures/aw.v1alpha2.yaml"),
    )
    .unwrap();
    let checked = validate(&config);
    assert_eq!(
        checked["result"]["config_revision"],
        "aef5bb405bf2bb261715c40dc183704ec0b1f4f0c5f63f601d4419be9a152ef8"
    );
    assert_eq!(
        checked["result"]["policy_source_sha256"],
        "aef5bb405bf2bb261715c40dc183704ec0b1f4f0c5f63f601d4419be9a152ef8"
    );
    assert!(checked["result"].get("policy_mapping_sha256").is_none());
    assert!(checked["result"].get("provider_versions").is_none());
}

#[test]
fn legacy_init_and_raw_byte_revision_are_unchanged() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), false);
    let bytes = fs::read(&config).unwrap();
    assert!(bytes.starts_with(b"apiVersion: aw/v1alpha1\n"));
    assert!(!root.path().join("aw.deployment.json").exists());
    let checked = validate(&config);
    assert_eq!(
        checked["result"]["config_revision"],
        format!("{:x}", sha2::Sha256::digest(&bytes))
    );
    assert!(checked["result"].get("policy_source_sha256").is_none());
}

#[test]
fn sdk_application_and_mcp_profiles_compile_the_same_bound_tool_name() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), true);
    let path = config.with_extension("deployment.json");
    let mut binding: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    binding["configuration"]["spec"]["agents"] =
        json!({"app":{"adapter":"sdk","argv":["/bin/true"]}});
    binding["targets"] = json!({"app":{"shell_tools":[{
        "native_name":"run_shell","provider_name":"run_shell","input_pointer":"/command"
    }]}});
    for profile in [None, Some("mcp.client.python"), Some("mcp.client.ts")] {
        if let Some(profile) = profile {
            binding["configuration"]["spec"]["agents"]["app"]["sdk"] =
                json!({"profiles":[profile]});
        }
        fs::write(&path, serde_json::to_vec(&binding).unwrap()).unwrap();
        let revision = validate(&config)["result"]["config_revision"].clone();
        let args = [
            text("--config"),
            config.display().to_string(),
            text("--agent"),
            text("app"),
        ];
        let show = run(&[vec![text("config"), text("show")], args.to_vec()].concat());
        let view: Value = serde_json::from_slice(&show.stdout).unwrap();
        assert_eq!(view["effective_revision"], revision);
        if profile.is_some() {
            let output = run(&[vec![text("plan")], args.to_vec()].concat());
            let plan: Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(plan["hook_plan"]["coverage"]["gaps"], json!([]));
            assert_eq!(
                plan["hook_plan"]["hooks"]["tool.before"]["steps"][0]["native"],
                false
            );
        }
        let effective = root.path().join(profile.unwrap_or("application"));
        let result = run(&[
            vec![text("config"), text("descriptor")],
            args.to_vec(),
            vec![
                text("--profile"),
                text("application-hooks"),
                text("--write-config"),
                effective.display().to_string(),
            ],
        ]
        .concat());
        let descriptor: Value = serde_json::from_slice(&result.stdout).unwrap();
        assert_eq!(descriptor["configuration_sha256"], revision);
        assert_eq!(validate(&effective)["result"]["config_revision"], revision);
        if let Some(profile) = profile {
            assert!(descriptor["instrumentation_profiles"]["profiles"][profile].is_string());
        }
    }
}
