//! Pinned instrumentation profiles exercise the same CLI and SDK startup as consumers.

#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;

#[test]
fn builtin_profile_launch_and_cooperative_control() {
    exercise_profile_launch("instrumentation.py", false);
}

#[test]
fn custom_profile_launch_and_cooperative_control() {
    exercise_profile_launch("instrumentation.py", true);
}

#[test]
fn generated_profiles_pin_python_commonjs_and_esm_tools() {
    exercise_profile_launch("profile_probe.py", false);
}

#[test]
fn profile_launch_uses_explicit_short_policy_binding() {
    exercise_profile_launch("profile_binding.py", false);
}

fn exercise_profile_launch(script: &str, custom: bool) {
    let fixture = support::Fixture::new();
    let mut command = std::process::Command::new("python3");
    command
        .arg(
            std::path::Path::new(env!("CARGO_MANIFEST_DIR"))
                .join("tests/fixtures/launcher")
                .join(script),
        )
        .arg(env!("CARGO_BIN_EXE_aw"));
    if custom {
        command.arg("custom");
    }
    let output = support::Process::spawn(&fixture, command)
        .finish_with_timeout(std::time::Duration::from_secs(120));
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
}

#[test]
fn builtin_projection_drives_descriptor_and_shadow_preflight() {
    use aw_core::{admission, resolver};
    use serde_json::json;

    let temp = tempfile::tempdir().unwrap();
    let validator = aw_config::Validator::new().unwrap();
    let mut value = validator
        .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
        .unwrap()
        .as_value()
        .clone();
    value["spec"]["daemon"]["state_dir"] = json!(temp.path());
    value["spec"]["events"] = json!({"tool.before":{"enabled":true,"required":true,"steps":[]}});
    value["spec"]["agents"] = json!({"app":{
        "adapter":"sdk", "argv":["python3","app.py"], "sdk":{"profiles":["fixture.python","fixture.second"]}
    }});
    let bytes = serde_json::to_vec(&value).unwrap();
    let config = validator.parse(&bytes).unwrap();
    let profiles =
        aw_config::instrumentation::profiles("app", &value["spec"]["agents"]["app"]).unwrap();
    let capabilities = aw_adapter::deployment::instrumentation_capabilities(&profiles).unwrap();
    assert_eq!(capabilities.events["tool.before"], ["observe"]);
    let descriptor = aw_core::descriptor::compile(
        &bytes,
        "app",
        capabilities.clone(),
        aw_core::descriptor::Availability::Required,
    )
    .unwrap();
    let binding = descriptor.instrumentation_profiles().unwrap();
    assert_eq!(binding.profiles.len(), 2);
    assert_eq!(binding.events["tool.before"], ["observe"]);
    let explicit = resolver::resolve_configuration(&config, "app", &[]).unwrap();
    let (shadow, steps) =
        resolver::resolve_shadow_preflight(&config, "app", &capabilities).unwrap();
    assert_eq!(explicit, shadow);
    assert!(steps.is_empty());
    let mut exaggerated = capabilities;
    exaggerated
        .events
        .get_mut("tool.before")
        .unwrap()
        .push("block".into());
    assert!(admission::preflight(&config, "app", &exaggerated).is_err());
    assert!(resolver::resolve_shadow_preflight(&config, "app", &exaggerated).is_err());
}

#[test]
fn generic_application_descriptor_retains_the_public_sdk_identity() {
    use serde_json::json;
    use std::{fs, os::unix::fs::PermissionsExt, process::Command};

    let root = tempfile::tempdir().unwrap();
    fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
    let config_path = root.path().join("aw.json");
    let mut value = aw_config::Validator::new()
        .unwrap()
        .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
        .unwrap()
        .as_value()
        .clone();
    value["spec"]["agents"] = json!({"app": {"adapter": "sdk", "argv": ["python3"]}});
    fs::write(&config_path, serde_json::to_vec(&value).unwrap()).unwrap();
    fs::set_permissions(&config_path, fs::Permissions::from_mode(0o600)).unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_aw"))
        .env("XDG_RUNTIME_DIR", root.path())
        .args(["config", "descriptor", "--config"])
        .arg(config_path)
        .args(["--agent", "app", "--profile", "application-hooks"])
        .output()
        .unwrap();
    assert!(
        output.status.success(),
        "{}",
        String::from_utf8_lossy(&output.stderr)
    );
    let descriptor = aw_contracts::deployment::DeploymentDescriptor::parse(&output.stdout).unwrap();
    assert_eq!(descriptor.profile().adapter, "sdk");
    assert_eq!(descriptor.profile().version, "aw-hook-source/v1");
    assert_eq!(descriptor.profile().entrypoint, "application");
    assert!(descriptor.instrumentation_profiles().is_none());
    assert!(!root.path().join("aw").exists());
}

#[test]
fn mcp_descriptors_bind_the_client_runtime_and_both_tool_hooks() {
    use serde_json::{json, Value};
    use sha2::{Digest, Sha256};
    use std::{fs, os::unix::fs::PermissionsExt, process::Command};

    let root = tempfile::tempdir().unwrap();
    fs::set_permissions(root.path(), fs::Permissions::from_mode(0o700)).unwrap();
    let path = root.path().join("aw.json");
    let mut config = aw_config::Validator::new()
        .unwrap()
        .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
        .unwrap()
        .as_value()
        .clone();
    for (id, runtime, command) in [
        ("mcp.client.python", "python", "python3"),
        ("mcp.client.ts", "js", "node"),
    ] {
        config["spec"]["agents"] = json!({"app": {
            "adapter":"sdk", "argv":[command], "sdk":{"profiles":[id]}
        }});
        fs::write(&path, serde_json::to_vec(&config).unwrap()).unwrap();
        fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
        let output = Command::new(env!("CARGO_BIN_EXE_aw"))
            .env("XDG_RUNTIME_DIR", root.path())
            .args(["instance", "setup", "--config"])
            .arg(&path)
            .args(["--agent", "app", "--directory"])
            .arg(root.path().join(runtime))
            .output()
            .unwrap();
        assert!(
            output.status.success(),
            "{}",
            String::from_utf8_lossy(&output.stderr)
        );
        let setup: Value = serde_json::from_slice(&output.stdout).unwrap();
        let bootstrap = std::path::Path::new(
            setup["environment"]["AW_PROFILE_BOOTSTRAP"]
                .as_str()
                .unwrap(),
        );
        assert_eq!(
            bootstrap.metadata().unwrap().permissions().mode() & 0o777,
            0o400
        );
        let bootstrap: Value = serde_json::from_slice(&fs::read(bootstrap).unwrap()).unwrap();
        let descriptor: Value = serde_json::from_slice(
            &fs::read(bootstrap["descriptorFile"].as_str().unwrap()).unwrap(),
        )
        .unwrap();
        let binding = &descriptor["instrumentation_profiles"];
        assert_eq!(binding["runtime"], runtime);
        assert_eq!(
            binding["events"],
            json!({"tool.before":["observe","block","replace_input"],
            "tool.after":["observe","replace_result"]})
        );
        assert_eq!(
            binding["failure_actions"],
            json!({"tool.after":["withhold_result"]})
        );
        let canonical = aw_contracts::instrumentation::builtin::select([id]).unwrap()[0]
            .to_canonical_bytes()
            .unwrap();
        assert_eq!(
            bootstrap["profiles"][id].as_str().unwrap().as_bytes(),
            canonical
        );
        assert_eq!(
            binding["profiles"][id],
            format!("{:x}", Sha256::digest(canonical))
        );
    }
}
