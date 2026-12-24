use serde_json::{json, Value};
use sha2::Digest;
use std::fs;
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};
use std::process::{Command, Output};

#[cfg(target_os = "linux")]
#[path = "short_policy/command_hooks.rs"]
mod command_hooks;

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
fn short_policy_runs_through_init_validate_show_and_descriptor() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), true);
    assert_eq!(
        fs::read(&config).unwrap(),
        include_bytes!("../../../tests/fixtures/aw.v1alpha2.yaml")
    );
    let binding = root.path().join("aw.deployment.json");
    let checked = validate(&config);
    let result = &checked["result"];
    assert!(result.get("schema_only").is_none());
    assert_eq!(
        result["policy_source_sha256"],
        "a4a93fe4320f37dcff9062a2acaedcc461feeb205b87047f944cb9b1a7bd4c64"
    );
    assert_eq!(result["provider_versions"]["sec-core"], "0.3.1");
    assert_eq!(result["provider_versions"]["tokenless"], "0.3.1");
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
fn default_binding_matches_only_the_initialized_policy_filename() {
    for (name, other) in [
        ("aw.yaml", "aw.yml"),
        ("aw.yml", "aw.yaml"),
        ("aw.yaml", "aw"),
    ] {
        let root = tempfile::tempdir().unwrap();
        fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let config = root.path().join(name);
        let binding = root.path().join("aw.deployment.json");
        let state = root.path().join("state");
        run(&[
            text("config"),
            text("init"),
            text("--short"),
            text("--prefix"),
            root.path().join("prefix").display().to_string(),
            text("--config"),
            config.display().to_string(),
            text("--state-dir"),
            state.display().to_string(),
            text("--qoder"),
            text("/bin/true"),
        ]);
        let document: Value = serde_json::from_slice(&fs::read(&binding).unwrap()).unwrap();
        assert_eq!(document["policy_file"], name);
        assert_eq!(
            document["configuration"]["spec"]["daemon"]["state_dir"],
            json!(state)
        );
        let checked = validate(&config);
        assert!(checked["result"].get("schema_only").is_none());
        let shown = run(&[
            "config",
            "show",
            "--config",
            config.to_str().unwrap(),
            "--agent",
            "qoder",
        ]
        .map(text));
        let view: Value = serde_json::from_slice(&shown.stdout).unwrap();
        assert_eq!(
            view["effective_revision"],
            checked["result"]["config_revision"]
        );
        // A delayed binding rename can leave both policies beside the winner's binding.
        let retained = root.path().join(other);
        fs::copy(&config, &retained).unwrap();
        check_mismatched_binding(&retained, &binding, name);
    }
}

fn check_mismatched_binding(retained: &Path, binding: &Path, winner: &str) {
    for action in ["show", "validate"] {
        let mut command = Command::new(env!("CARGO_BIN_EXE_aw"));
        command.args(["config", action, "--config"]).arg(retained);
        if action == "show" {
            command.args(["--agent", "qoder"]);
        }
        let result = command.output().unwrap();
        assert_eq!(result.status.code(), Some(1));
        assert!(result.stdout.is_empty());
        let error = String::from_utf8(result.stderr).unwrap();
        assert!(
            error.contains(winner)
                && error.contains(retained.to_str().unwrap())
                && error.contains("--binding"),
            "{error}"
        );
        assert!(command
            .arg("--binding")
            .arg(binding)
            .output()
            .unwrap()
            .status
            .success());
    }
}

#[test]
fn legacy_binding_accepts_an_aw_json_filename_with_the_same_stem() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), true);
    let binding = root.path().join("aw.deployment.json");
    let retained = root.path().join("aw.json");
    fs::copy(&config, &retained).unwrap();
    let mut legacy: Value = serde_json::from_slice(&fs::read(&binding).unwrap()).unwrap();
    assert_eq!(
        legacy.as_object_mut().unwrap().remove("policy_file"),
        Some(json!("aw.yaml"))
    );
    fs::write(binding, legacy.to_string()).unwrap();
    assert_eq!(
        validate(&retained)["result"]["config_revision"],
        validate(&config)["result"]["config_revision"]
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
    let output = run(&[
        text("config"),
        text("validate"),
        text("--config"),
        config.display().to_string(),
    ]);
    assert_eq!(
        String::from_utf8(output.stdout).unwrap(),
        "schema-only check passed (missing deployment binding). Cross-references and capabilities were not checked.\n"
    );
    let checked = validate(&config);
    assert_eq!(checked["result"]["schema_only"], true);
    assert_eq!(
        checked["result"]["config_revision"],
        "a4a93fe4320f37dcff9062a2acaedcc461feeb205b87047f944cb9b1a7bd4c64"
    );
    assert_eq!(
        checked["result"]["policy_source_sha256"],
        "a4a93fe4320f37dcff9062a2acaedcc461feeb205b87047f944cb9b1a7bd4c64"
    );
    assert!(checked["result"].get("policy_mapping_sha256").is_none());
    assert!(checked["result"].get("provider_versions").is_none());
}

#[test]
fn broken_binding_link_fails_validation() {
    let root = tempfile::tempdir().unwrap();
    let config = root.path().join("aw.yaml");
    fs::write(&config, "apiVersion: aw/v1alpha2\nproviders: {}\n").unwrap();
    std::os::unix::fs::symlink("missing.json", config.with_extension("deployment.json")).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_aw"))
        .args(["config", "validate", "--config"])
        .arg(config)
        .output()
        .unwrap();
    assert_eq!(output.status.code(), Some(1));
    assert!(String::from_utf8_lossy(&output.stderr).contains("requires deployment binding"));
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
    let optional = root.path().join("optional.yaml");
    fs::write(&optional, "apiVersion: aw/v1alpha2\nproviders:\n  tokenless:\n    tool_output_compression: best_effort\n").unwrap();
    fs::set_permissions(&optional, fs::Permissions::from_mode(0o600)).unwrap();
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
        assert_eq!(descriptor["availability"], "required");
        if let Some(profile) = profile {
            assert!(descriptor["instrumentation_profiles"]["profiles"][profile].is_string());
        }
        let result = run(&[
            "config",
            "descriptor",
            "--config",
            optional.to_str().unwrap(),
            "--binding",
            path.to_str().unwrap(),
            "--agent",
            "app",
            "--profile",
            "application-hooks",
        ]
        .map(text));
        let descriptor: Value = serde_json::from_slice(&result.stdout).unwrap();
        assert_eq!(descriptor["availability"], "native_fallback");
    }
}

#[test]
fn bound_short_policy_allows_only_one_result_replacement_per_target() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), true);
    let binding = config.with_extension("deployment.json");
    let scan = "    shell_scan: enforce\n";
    let mask = "    tool_output_mask: best_effort\n";
    let compress = "  tokenless:\n    tool_output_compression: best_effort\n";
    let conflict = "multiple result replacement owners for one target";
    for (capabilities, valid) in [
        (format!("{scan}{mask}{compress}"), false),
        (format!("{mask}{compress}"), false),
        (format!("{scan}{mask}"), true),
        (format!("{scan}{compress}"), true),
    ] {
        let policy = format!("apiVersion: aw/v1alpha2\nproviders:\n  sec-core:\n{capabilities}");
        fs::write(&config, &policy).unwrap();
        let output = Command::new(env!("CARGO_BIN_EXE_aw"))
            .args(["config", "validate", "--config"])
            .arg(&config)
            .arg("--binding")
            .arg(&binding)
            .output()
            .unwrap();
        let stderr = String::from_utf8_lossy(&output.stderr);
        assert_eq!(output.status.success(), valid, "{policy}\n{stderr}");
        if !valid {
            assert!(stderr.contains(conflict), "{policy}\n{stderr}");
        }
    }
}

#[test]
fn compression_alone_has_only_optional_after_routes() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), true);
    let path = config.with_extension("deployment.json");
    let mut binding: Value = serde_json::from_slice(&fs::read(&path).unwrap()).unwrap();
    binding["configuration"]["spec"]["agents"] =
        json!({"app":{"adapter":"qoder-sdk","argv":["/bin/true"]}});
    fs::write(&path, serde_json::to_vec(&binding).unwrap()).unwrap();
    let source = "apiVersion: aw/v1alpha2\nproviders:\n  tokenless:\n    tool_output_compression: ";
    fs::write(&config, format!("{source}enforce\n")).unwrap();
    let rejected = Command::new(env!("CARGO_BIN_EXE_aw"))
        .args(["config", "validate", "--config"])
        .arg(&config)
        .output()
        .unwrap();
    assert!(!rejected.status.success());
    fs::write(&config, format!("{source}best_effort\n")).unwrap();
    let effective = root.path().join("effective.json");
    let args = [
        "config",
        "descriptor",
        "--config",
        config.to_str().unwrap(),
        "--agent",
        "app",
        "--profile",
        "qoder-public-hooks",
    ];
    let mut write_args = args.map(text).to_vec();
    write_args.extend([
        text("--write-config"),
        effective.to_string_lossy().into_owned(),
    ]);
    let out = run(&write_args);
    let descriptor: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(descriptor["availability"], "native_fallback");
    assert_eq!(
        descriptor["tool_policy"],
        json!({"tool.after":{"best_effort":["*"]}})
    );
    let expanded: Value = serde_json::from_slice(&fs::read(&effective).unwrap()).unwrap();
    let events = expanded["spec"]["events"].as_object().unwrap();
    assert_eq!(events.len(), 1);
    assert_eq!(events["tool.after"]["required"], false);
    assert_eq!(events["tool.after"]["steps"][0]["operation"], "post_tool");

    fs::write(&config, "apiVersion: aw/v1alpha2\nproviders: {}\n").unwrap();
    let empty: Value = serde_json::from_slice(&run(&args.map(text)).stdout).unwrap();
    assert_eq!(empty["availability"], "native_fallback");
    assert_eq!(empty["tool_policy"], json!({}));

    let mask = "apiVersion: aw/v1alpha2\nproviders:\n  sec-core:\n    tool_output_mask: ";
    fs::write(&config, format!("{mask}enforce\n")).unwrap();
    let rejected = Command::new(env!("CARGO_BIN_EXE_aw"))
        .args(args)
        .output()
        .unwrap();
    assert!(!rejected.status.success());
    assert!(String::from_utf8_lossy(&rejected.stderr).contains("failure action is not supported"));
    fs::write(&config, format!("{mask}best_effort\n")).unwrap();
    let out = run(&args.map(text));
    let descriptor: Value = serde_json::from_slice(&out.stdout).unwrap();
    assert_eq!(descriptor["availability"], "native_fallback");
}

#[test]
fn plan_can_require_complete_coverage_without_changing_the_report() {
    let root = tempfile::tempdir().unwrap();
    let config = initialize(root.path(), true);
    let source = root.path().join("source.json");
    let policy = fs::read_to_string(&config).unwrap();
    let observer = r#"hooks:
  tool.after:
    - {id: audit, command: [/bin/false], effect: observe, tools: ["*"], mode: best_effort}
"#;
    fs::write(&config, format!("{policy}\n{observer}")).unwrap();
    let declaration = json!({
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
    });
    let run_both = |source: Option<&Path>| {
        let mut command = Command::new(env!("CARGO_BIN_EXE_aw"));
        command
            .args(["plan", "--config"])
            .arg(&config)
            .args(["--agent", "qoder"]);
        if let Some(path) = source {
            command.arg("--source").arg(path);
        }
        let default = command.output().unwrap();
        let strict = command.arg("--require-complete").output().unwrap();
        (default, strict)
    };

    let compare = |candidate: &Value, exit_code| {
        fs::write(&source, serde_json::to_vec(candidate).unwrap()).unwrap();
        let (output, strict) = run_both(Some(&source));
        assert!(output.status.success(), "{output:?}");
        assert_eq!(strict.status.code(), Some(exit_code));
        assert_eq!(strict.stdout, output.stdout);
        assert!(strict.stderr.is_empty());
        let plan: Value = serde_json::from_slice(&output.stdout).unwrap();
        assert_eq!(plan["source_readiness"], "unknown");
        plan
    };
    let plan = compare(&declaration, 0);
    assert_eq!(plan["hook_plan"]["adapter"], "qoder");
    assert_eq!(plan["hook_plan"]["coverage"]["gaps"], json!([]));

    let mut partial = declaration;
    partial["hooks"]["tool.after"] = json!({
        "mode":"observe","effects":["observe"],"failure_actions":["report"]
    });
    let plan = compare(&partial, 1);
    let coverage = &plan["hook_plan"]["coverage"];
    assert_eq!(coverage["gaps"], json!([]));
    assert!(coverage["satisfied"]
        .as_array()
        .unwrap()
        .iter()
        .any(|hook| hook["event"] == "tool.after"
            && hook["unavailable_optional_steps"]
                .as_array()
                .is_some_and(|steps| steps.len() == 1)));

    partial["hooks"]
        .as_object_mut()
        .unwrap()
        .remove("tool.after");
    let plan = compare(&partial, 1);
    assert_eq!(
        plan["hook_plan"]["coverage"]["gaps"][0]["event"],
        "tool.after"
    );

    let (default, strict) = run_both(None);
    assert!(!strict.status.success());
    assert!(strict.stdout.is_empty());
    assert_eq!(strict.status, default.status);
    assert_eq!(strict.stderr, default.stderr);
    assert!(String::from_utf8_lossy(&strict.stderr).contains("tool.before"));
}
