//! Explicit startup setup owns its private assets and preserves unrelated settings.
#![cfg(target_os = "linux")]
#[allow(dead_code)]
#[path = "launcher/support.rs"]
mod support;

use serde_json::{json, Value};
use std::{fs, os::unix::fs::PermissionsExt};
use support::Fixture;

#[test]
fn qoder_setup_keeps_a_referenced_descriptor_until_removal() {
    let fixture = Fixture::new();
    fixture.save(&fixture.document());
    let profile = fixture.root.join("home/.qoder");
    fs::create_dir(&profile).unwrap();
    fs::set_permissions(&profile, fs::Permissions::from_mode(0o700)).unwrap();
    let settings = profile.join("settings.json");
    let startup = fixture.root.join("startup \"quoted\"");
    let descriptor = startup.join("aw-native-bootstrap.json");
    let setup = || {
        let mut command = fixture.command();
        command
            .args(["instance", "setup", "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "qoder", "--directory"])
            .arg(&startup);
        command
    };
    let remove = || {
        let mut command = setup();
        command.arg("--remove");
        assert_eq!(fixture.successful(command)["removed"], true);
        assert!(!descriptor.exists());
        let remaining: Value = serde_json::from_slice(&fs::read(&settings).unwrap()).unwrap();
        assert_eq!(remaining, json!({"theme":"dark"}));
    };

    fs::write(&settings, br#"{"disableAllHooks":true}"#).unwrap();
    fs::set_permissions(&settings, fs::Permissions::from_mode(0o644)).unwrap();
    assert!(!fixture.run(setup()).status.success());
    assert!(!startup.exists());

    fs::write(&settings, br#"{"theme":"dark"}"#).unwrap();
    fixture.successful(setup());
    let original = fs::read(&descriptor).unwrap();
    let result = fixture.run(setup());
    assert!(!result.status.success());
    assert_eq!(fs::read(&descriptor).unwrap(), original);
    remove();

    // An unrelated malformed event permits publication but prevents safe rollback.
    fs::write(&settings, br#"{"theme":"dark","hooks":{"Other":false}}"#).unwrap();
    let command = setup();
    let mut failed_output = std::process::Command::new("/bin/sh");
    failed_output
        .env("HOME", fixture.root.join("home"))
        .args(["-c", r#"exec "$@" > /dev/full"#, "sh"])
        .arg(command.get_program())
        .args(command.get_args());
    let result = fixture.run(failed_output);
    assert!(!result.status.success());
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(error.contains("Hook rollback failed"), "{error}");
    assert!(error.contains("aw instance setup --remove"), "{error}");
    assert!(descriptor.is_file());
    let mut published: Value = serde_json::from_slice(&fs::read(&settings).unwrap()).unwrap();
    assert_eq!(
        published["hooks"]["PreToolUse"][0]["hooks"][0]["args"][2],
        json!(descriptor)
    );
    published["hooks"].as_object_mut().unwrap().remove("Other");
    fs::write(&settings, published.to_string()).unwrap();
    remove();
}

#[test]
fn qoder_setup_rejects_a_new_policy_when_hooks_still_reference_a_missing_descriptor() {
    let fixture = Fixture::new();
    let profile = fixture.root.join("home/.qoder");
    fs::create_dir(&profile).unwrap();
    fs::set_permissions(&profile, fs::Permissions::from_mode(0o700)).unwrap();
    let settings = profile.join("settings.json");
    let startup = fixture.root.join("startup");
    let descriptor = startup.join("aw-native-bootstrap.json");
    let setup = |name: &str| {
        let config = fixture.root.join(name);
        let mut document = fixture.document();
        document["spec"]["daemon"]["state_dir"] = json!(config.with_extension("state"));
        fs::write(&config, document.to_string()).unwrap();
        let mut command = fixture.command();
        command
            .args(["instance", "setup", "--config"])
            .arg(config)
            .args(["--agent", "qoder", "--directory"])
            .arg(&startup);
        command
    };
    fixture.successful(setup("first.yaml"));
    let original = fs::read(&settings).unwrap();
    fs::remove_file(&descriptor).unwrap();
    let result = fixture.run(setup("second.yaml"));
    assert!(!result.status.success());
    let error = String::from_utf8(result.stderr).unwrap();
    assert!(error.contains("already installed"), "{error}");
    assert!(!descriptor.try_exists().unwrap());
    assert_eq!(fs::read(settings).unwrap(), original);
}

#[test]
fn python_setup_is_explicit_private_and_preserves_existing_startup() {
    let fixture = Fixture::new();
    let mut document = fixture.document();
    document["spec"]["agents"] = json!({"native":{"adapter":"qwenpaw","argv":["qwenpaw","app"]}});
    fixture.save(&document);
    let environment = fixture.root.join("venv");
    let site = environment.join("lib/python3.12/site-packages");
    fs::create_dir_all(&site).unwrap();
    fs::set_permissions(&site, fs::Permissions::from_mode(0o700)).unwrap();
    fs::write(environment.join("pyvenv.cfg"), "home = /fixture/python\n").unwrap();
    fs::write(site.join("sitecustomize.py"), "USER_STARTUP = True\n").unwrap();
    let setup = || {
        let mut command = fixture.command();
        command
            .args(["instance", "setup", "--config"])
            .arg(fixture.root.join("aw.json"))
            .args(["--agent", "native", "--directory"])
            .arg(&site);
        command
    };
    let receipt = fixture.successful(setup());
    assert_eq!(receipt["environment"].as_object().unwrap().len(), 1);
    assert_eq!(receipt["files"].as_array().unwrap().len(), 3);
    for path in receipt["files"].as_array().unwrap() {
        assert_eq!(
            fs::metadata(path.as_str().unwrap())
                .unwrap()
                .permissions()
                .mode()
                & 0o777,
            0o600
        );
    }
    let descriptor: Value = serde_json::from_slice(
        &fs::read(
            receipt["environment"]["AW_INSTANCE_BOOTSTRAP"]
                .as_str()
                .unwrap(),
        )
        .unwrap(),
    )
    .unwrap();
    assert_eq!(descriptor.as_object().unwrap().len(), 3);
    assert_eq!(descriptor["agent"], "native");
    assert!(!fixture.run(setup()).status.success());
    assert_eq!(
        fs::read_to_string(site.join("sitecustomize.py")).unwrap(),
        "USER_STARTUP = True\n"
    );
    assert!(!fixture.root.join("state").exists());
}

#[test]
fn node_setup_quotes_preload_paths_and_keeps_native_settings() {
    let fixture = Fixture::new();
    let mut document = fixture.document();
    document["spec"]["agents"] =
        json!({"native":{"adapter":"openclaw","argv":["openclaw","gateway","run"]}});
    fixture.save(&document);
    let settings = fixture.root.join("openclaw.json");
    fs::write(&settings, "{\"user\":true}\n").unwrap();
    let state = fixture.root.join("native-state");
    fs::create_dir(&state).unwrap();
    let mut command = fixture.command();
    command
        .args(["instance", "setup", "--config"])
        .arg(fixture.root.join("aw.json"))
        .args(["--agent", "native", "--directory"])
        .arg(fixture.root.join("startup space"))
        .arg("--native-settings")
        .arg(&settings)
        .arg("--native-state-dir")
        .arg(&state)
        .env("NODE_OPTIONS", "--no-warnings");
    let receipt = fixture.successful(command);
    let mut node = std::process::Command::new("node");
    node.arg("--version");
    for (name, value) in receipt["environment"].as_object().unwrap() {
        node.env(name, value.as_str().unwrap());
    }
    assert!(receipt["environment"]["NODE_OPTIONS"]
        .as_str()
        .unwrap()
        .starts_with("--no-warnings "));
    let result = fixture.run(node);
    assert!(
        result.status.success(),
        "{}",
        String::from_utf8_lossy(&result.stderr)
    );
    assert_eq!(fs::read_to_string(settings).unwrap(), "{\"user\":true}\n");
    assert_eq!(fs::read_dir(state).unwrap().count(), 0);
    assert!(!fixture.root.join("state").exists());
}
