//! Pinned file admission is independent of the target language runtime.

use aw_core::instrumentation::Profiles;
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use std::{
    fs,
    os::unix::fs::{symlink, PermissionsExt},
    path::Path,
};

fn load(agent: &Value) -> Result<Profiles, aw_core::admission::AdmissionError> {
    let mut doc =
        aw_config::parse_value(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))?;
    doc["spec"]["agents"] = json!({"app":agent});
    doc["spec"]["agents"]["app"]["argv"] = json!(["app"]);
    let config = aw_config::Validator::new()?.parse(&serde_json::to_vec(&doc).unwrap())?;
    Profiles::load(&config, "app")
}

fn profile(id: &str) -> Value {
    let mut value: Value = serde_json::from_slice(include_bytes!(
        "../../aw-contracts/src/instrumentation/builtin/mcp.client.python.json"
    ))
    .unwrap();
    value["origin"] = json!("custom");
    value["id"] = json!(id);
    value
}

fn pin(path: &Path, value: &Value) -> Value {
    let bytes = serde_json::to_vec_pretty(value).unwrap();
    fs::write(path, &bytes).unwrap();
    fs::set_permissions(path, fs::Permissions::from_mode(0o600)).unwrap();
    json!({"path":path, "sha256":format!("{:x}", Sha256::digest(bytes))})
}

#[test]
fn assets_reject_drift_aliases_unsafe_modes_and_oversized_input() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("tools.json");
    let file = pin(&path, &profile("app.tools"));
    let mut agent = json!({"adapter":"sdk","sdk":{"profile_files":[file]}});
    for mode in [0o400, 0o600, 0o640, 0o644, 0o700] {
        fs::set_permissions(&path, fs::Permissions::from_mode(mode)).unwrap();
        assert_eq!(load(&agent).is_ok(), matches!(mode, 0o400 | 0o600));
    }
    fs::set_permissions(&path, fs::Permissions::from_mode(0o600)).unwrap();
    fs::write(&path, b"{}").unwrap();
    assert!(load(&agent).is_err());
    agent["sdk"]["profile_files"][0] = pin(&path, &profile("app.tools"));
    let alias = dir.path().join("alias");
    symlink(&path, &alias).unwrap();
    agent["sdk"]["profile_files"][0]["path"] = json!(alias);
    assert!(load(&agent).is_err());
    let parent = dir.path().join("parent");
    symlink(dir.path(), &parent).unwrap();
    agent["sdk"]["profile_files"][0]["path"] = json!(parent.join("tools.json"));
    assert!(load(&agent).is_err());
    let mut oversized = serde_json::to_vec(&profile("app.tools")).unwrap();
    oversized.resize(1024 * 1024 + 1, b' ');
    fs::write(&path, &oversized).unwrap();
    agent["sdk"]["profile_files"] =
        json!([{"path":path,"sha256":format!("{:x}",Sha256::digest(oversized))}]);
    assert!(load(&agent).is_err());
}

#[test]
fn configured_profiles_share_one_runtime_and_distinct_ids_and_seams() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profile");
    let second = dir.path().join("second");
    let asset = pin(&path, &profile("app.tools"));
    let mut agent = json!({"adapter":"sdk","sdk":{"profile_files":[asset]}});
    let profiles = load(&agent).unwrap();
    assert_eq!(
        profiles.documents()["app.tools"],
        fs::read_to_string(&path).unwrap()
    );
    for builtin in ["mcp.client.ts", "mcp.client.python"] {
        agent["sdk"]["profiles"] = json!([builtin]);
        assert!(load(&agent).is_err());
    }
    for id in ["app.tools", "app.other"] {
        let mut duplicate = profile(id);
        duplicate["targets"][0]["id"] = json!("another-seam");
        agent["sdk"] = json!({"profile_files":[asset,pin(&second,&duplicate)]});
        assert!(load(&agent).is_err());
    }
    for (id, origin) in [("mcp.client.python", "custom"), ("app.tools", "builtin")] {
        let mut bad = profile(id);
        bad["origin"] = json!(origin);
        agent["sdk"] = json!({"profile_files":[pin(&path,&bad)]});
        assert!(load(&agent).is_err());
    }
}

#[test]
fn one_admission_keeps_its_payload_but_the_next_reopens_the_file() {
    use aw_core::{admission::AdmissionEngine, descriptor, instrumentation};

    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("tools.json");
    let file = pin(&path, &profile("app.tools"));
    let mut config =
        aw_config::parse_value(include_bytes!("../../aw-config/examples/aw.minimal.yaml")).unwrap();
    config["spec"]["agents"] = json!({"app": {
        "adapter": "sdk", "argv": ["python3"], "sdk": {"profile_files": [file]}
    }});
    let bytes = serde_json::to_vec(&config).unwrap();
    let engine = AdmissionEngine::new().unwrap();
    let input = engine.load(&bytes, "app").unwrap();
    let capabilities = instrumentation::capabilities(input.profiles().source().unwrap());
    fs::remove_file(path).unwrap();

    let candidate = input.preflight(capabilities.clone()).unwrap();
    let endpoint = dir.path().join("aw.sock");
    let descriptor = descriptor::from_candidate(
        &candidate,
        descriptor::Availability::Required,
        Default::default(),
        Some(&endpoint),
    )
    .unwrap();
    let payload = &candidate.profiles().documents()["app.tools"];
    assert_eq!(
        descriptor.instrumentation_profiles().unwrap().profiles["app.tools"],
        format!("{:x}", Sha256::digest(payload.as_bytes()))
    );
    assert!(engine.preflight(&bytes, "app", capabilities).is_err());
}
