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

fn application_profile(id: &str, name: &str) -> Value {
    let mut p = profile(id);
    p["package"] = json!({"name":"my-tools", "versions":"==1.0.0"});
    let t = &mut p["targets"][0];
    t["module"] = json!("my_tools");
    t["qualname"] = json!("read_file");
    t["code_sha256"] = json!("b".repeat(64));
    t["fields"]["tool_name"] = json!({"const":name});
    p
}

#[test]
fn hybrid_plan_routes_only_the_pinned_tool_and_checks_both_ceilings() {
    use aw_core::{
        admission::{preflight, AdapterCapabilities},
        instrumentation,
        resolver::{resolve_configuration, resolve_shadow_preflight, source_from_adapter},
    };
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("tools.json");
    let mut profile = application_profile("custom.fs", "app.read");
    let mut doc =
        aw_config::parse_value(include_bytes!("../../aw-config/examples/aw.minimal.yaml")).unwrap();
    doc["spec"]["agents"]["qoder"]["sdk"] = json!({
        "profiles":["mcp.client.python","mcp.client.ts"],
        "profile_files":[pin(&file,&profile)]
    });
    doc["spec"]["providers"]["check"] = json!({
        "transport":{"type":"stdio","location":"agent","argv":["/bin/true"]},
        "timeout_ms":1000,"max_output_bytes":32
    });
    doc["spec"]["events"]["tool.before"]["steps"] = json!([
        {"id":"check","provider":"check","effects":["block"],"on_error":"block"}
    ]);
    let parse = |doc: &Value| {
        aw_config::Validator::new()
            .unwrap()
            .parse(&serde_json::to_vec(doc).unwrap())
            .unwrap()
    };
    let config = parse(&doc);
    let caps = AdapterCapabilities {
        adapter: "qoder".into(),
        version: "fixture".into(),
        entrypoint: "native".into(),
        post_permission: false,
        failure_actions: Default::default(),
        events: [
            ("tool.before".into(), vec!["observe".into(), "block".into()]),
            ("tool.after".into(), vec!["observe".into()]),
        ]
        .into(),
    };
    let native = source_from_adapter(&caps).unwrap();
    let plan = resolve_configuration(&config, "qoder", std::slice::from_ref(&native)).unwrap();
    let (shadow, steps) = resolve_shadow_preflight(&config, "qoder", &caps).unwrap();
    assert_eq!(plan, shadow);
    use aw_core::admission::{validate_target, AdmissionEngine, AdmissionError};
    validate_target(&config, "qoder").unwrap();
    // Bind uses this candidate preflight before Provider discovery.
    let engine = AdmissionEngine::new().unwrap();
    let input = engine
        .load(&serde_json::to_vec(&doc).unwrap(), "qoder")
        .unwrap();
    assert!(matches!(input.preflight(caps.clone()),
        Err(AdmissionError::Rejected(reason)) if reason.contains("hybrid instrumentation")));
    assert!(preflight(&config, "qoder", &caps).is_err());
    assert_eq!(steps.len(), 1);
    for event in ["tool.before", "tool.after"] {
        let custom = plan.hook_for_tool(event, "app.read").unwrap();
        assert_eq!(custom.dispatch_owner().unwrap().source_id, "custom.fs");
        assert!(custom.steps.iter().all(|s| s.dispatch_owner == "custom.fs"));
        let default = plan.hook_for_tool(event, "Bash").unwrap();
        assert_eq!(default.dispatch_owner().unwrap().source_id, "qoder");
        assert!(default.observation_sources.is_empty());
    }
    let profiles = Profiles::load(&config, "qoder").unwrap();
    assert_eq!(profiles.documents().len(), 1);
    let sdk = instrumentation::capabilities(profiles.source().unwrap());
    assert!(preflight(&config, "qoder", &sdk).is_err());
    assert!(resolve_configuration(&config, "qoder", &[]).is_err());
    let mut duplicate = serde_json::to_value(&native).unwrap();
    duplicate["source_id"] = json!("another-native");
    let other = aw_contracts::source::SourceCapability::from_value(duplicate).unwrap();
    assert!(resolve_configuration(&config, "qoder", &[native.clone(), other]).is_err());
    profile["targets"][0]["hooks"]["tool.before"]["effects"] = json!(["observe"]);
    profile["targets"][0]["hooks"]["tool.before"]["failure_actions"] = json!(["report"]);
    doc["spec"]["agents"]["qoder"]["sdk"]["profile_files"] = json!([pin(&file, &profile)]);
    let limited = parse(&doc);
    Profiles::load(&limited, "qoder").unwrap();
    assert!(preflight(&limited, "qoder", &caps).is_err());
    assert!(resolve_configuration(&limited, "qoder", std::slice::from_ref(&native)).is_err());
    doc["spec"]["events"]["tool.before"]["steps"][0]["match"] =
        json!({"exclude_tools":["native:qoder:app.read"]});
    let scoped = parse(&doc);
    let plan = resolve_configuration(&scoped, "qoder", &[native]).unwrap();
    assert!(plan
        .hook_for_tool("tool.before", "app.read")
        .unwrap()
        .steps
        .is_empty());
    assert_eq!(
        plan.hook_for_tool("tool.before", "Bash")
            .unwrap()
            .steps
            .len(),
        1
    );
    assert!(preflight(&scoped, "qoder", &caps).is_err());
}

#[test]
fn hybrid_profiles_reject_dynamic_names_renamed_clients_and_duplicate_owners() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("profile");
    let other = dir.path().join("second");
    let agent = |files: Value| json!({"adapter":"qoder","sdk":{"profile_files":files}});
    let valid = application_profile("custom.fs", "app.read");
    let mut dynamic = valid.clone();
    dynamic["targets"][0]["fields"]["tool_name"] = json!({"from":"arg.0","codec":"text"});
    let mut client = profile("renamed");
    client["targets"][0]["fields"]["tool_name"] = json!({"const":"app.read"});
    let mut renamed = client.clone();
    renamed["package"]["name"] = json!("elsewhere");
    for invalid in [
        dynamic,
        client,
        renamed,
        application_profile("custom.fs", "Bash"),
        application_profile("qoder", "app.read"),
    ] {
        let file = pin(&path, &invalid);
        assert!(load(&json!({"adapter":"sdk","sdk":{"profile_files":[file]}})).is_ok());
        assert!(load(&agent(json!([file]))).is_err());
    }
    let file = pin(&path, &valid);
    let mut second = application_profile("other.fs", "app.read");
    second["targets"][0]["qualname"] = json!("another_function");
    assert!(load(&agent(json!([file, pin(&other, &second)]))).is_err());
    second["targets"][0]["fields"]["tool_name"] = json!({"const":"app.another"});
    assert!(load(&agent(json!([file, pin(&other, &second)]))).is_ok());
}

#[test]
fn native_boundaries_reserve_the_js_client_and_admit_a_pinned_async_wrapper() {
    let mut js: Value = serde_json::from_slice(include_bytes!(
        "../../aw-contracts/src/instrumentation/builtin/mcp.client.ts.json"
    ))
    .unwrap();
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("js.json");
    js["origin"] = json!("custom");
    js["id"] = json!("files");
    js["targets"][0]["fields"]["tool_name"] = json!({"const":"app.read"});
    let agent =
        |profile: &Value| json!({"adapter":"pi","sdk":{"profile_files":[pin(&path,profile)]}});
    assert!(load(&agent(&js)).is_err());
    js["package"]["name"] = json!("my-tools");
    js["targets"][0]["module"] = json!("my-tools/index.js");
    js["targets"][0]["qualname"] = json!("readFile");
    let profiles = load(&agent(&js)).unwrap();
    assert_eq!(
        profiles.source().unwrap().kind(),
        aw_contracts::source::SourceKind::Js
    );
}

#[test]
fn missing_application_phases_cannot_fall_back_to_the_native_owner() {
    use aw_core::{
        admission::AdapterCapabilities,
        resolver::{resolve_configuration, source_from_adapter},
    };
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("tools.json");
    let validator = aw_config::Validator::new().unwrap();
    for missing in ["tool.before", "tool.after"] {
        let mut profile = application_profile("custom.fs", "app.read");
        let target = &mut profile["targets"][0];
        target["hooks"].as_object_mut().unwrap().remove(missing);
        if missing == "tool.after" {
            target["fields"].as_object_mut().unwrap().remove("result");
        }
        let mut doc =
            aw_config::parse_value(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
                .unwrap();
        doc["spec"]["agents"]["qoder"]["sdk"] = json!({"profile_files":[pin(&file, &profile)]});
        doc["spec"]["providers"]["check"] = json!({
            "transport":{"type":"stdio","location":"agent","argv":["/bin/true"]},
            "timeout_ms":1000,"max_output_bytes":32
        });
        doc["spec"]["events"] = json!({missing:{"enabled":true,"required":true,"steps":[{
            "id":"check","provider":"check","effects":["observe"],"on_error":"report",
            "match":{"tools":["native:qoder:app.read"]}
        }]}});
        let caps = AdapterCapabilities {
            adapter: "qoder".into(),
            version: "fixture".into(),
            entrypoint: "native".into(),
            post_permission: false,
            failure_actions: Default::default(),
            events: [(missing.into(), vec!["observe".into()])].into(),
        };
        let native = source_from_adapter(&caps).unwrap();
        let resolve = |doc: &Value| {
            let config = validator.parse(&serde_json::to_vec(doc).unwrap()).unwrap();
            Profiles::load(&config, "qoder").unwrap();
            resolve_configuration(&config, "qoder", std::slice::from_ref(&native))
        };
        let err = resolve(&doc).unwrap_err();
        assert!(
            err.to_string().contains("missing application tool phase"),
            "{err}"
        );
        let mut optional = doc.clone();
        optional["spec"]["events"][missing]["required"] = json!(false);
        optional["spec"]["events"][missing]["steps"][0]["assurance"] = json!("best_effort");
        let plan = resolve(&optional).unwrap();
        assert!(!plan.coverage().is_complete());
        assert_eq!(
            plan.coverage().satisfied[0].unavailable_optional_steps,
            ["check"]
        );
        assert!(plan.hook(missing).unwrap().steps.is_empty());
        assert!(plan.hook_for_tool(missing, "app.read").is_none());
        let shadow = |doc: &Value| {
            let config = validator.parse(&serde_json::to_vec(doc).unwrap()).unwrap();
            aw_core::resolver::resolve_shadow_preflight(&config, "qoder", &caps).unwrap()
        };
        let (same, steps) = shadow(&optional);
        assert_eq!(same, plan);
        assert!(steps.is_empty());
        for selectors in [
            json!(["native:qoder:app.read", "native:qoder:Bash"]),
            json!(["*"]),
        ] {
            optional["spec"]["events"][missing]["steps"][0]["match"]["tools"] = selectors;
            let plan = resolve(&optional).unwrap();
            assert!(!plan.coverage().is_complete());
            assert!(plan.coverage().satisfied[0]
                .unavailable_optional_steps
                .is_empty());
            assert_eq!(
                plan.coverage().satisfied[0].unavailable_application_tools,
                ["app.read"]
            );
            assert!(plan.hook_for_tool(missing, "app.read").is_none());
            assert_eq!(
                plan.hook_for_tool(missing, "Bash").unwrap().steps[0].step_id,
                "check"
            );
            let (same, steps) = shadow(&optional);
            assert_eq!(same, plan);
            let event = |name: &str| json!({"agent":{"adapter":"qoder"},"tool":{"name":name,"native_name":name}});
            assert!(!steps[0].matches_tool(&event("app.read")));
            assert!(steps[0].matches_tool(&event("Bash")));
        }
        optional["spec"]["events"][missing]["match"] = json!({"tools":["native:qoder:app.read"]});
        assert!(resolve(&optional)
            .unwrap()
            .hook(missing)
            .unwrap()
            .steps
            .is_empty());
        doc["spec"]["events"][missing]["steps"][0]["match"] =
            json!({"exclude_tools":["native:qoder:app.read"]});
        let plan = resolve(&doc).unwrap();
        assert!(plan.coverage().is_complete());
        assert_eq!(
            plan.hook(missing).unwrap().steps[0].exclude_tools,
            ["native:qoder:app.read"]
        );
    }
}

#[test]
fn optional_effects_are_checked_per_function_in_the_plan_and_shadow_steps() {
    use aw_core::{
        admission::AdapterCapabilities,
        resolver::{resolve_configuration, resolve_shadow_preflight, source_from_adapter},
    };
    let dir = tempfile::tempdir().unwrap();
    let file = dir.path().join("tools.json");
    let mut profile = application_profile("custom.fs", "app.read");
    let mut other = profile["targets"][0].clone();
    other["qualname"] = json!("read_other");
    other["id"] = json!("other");
    other["fields"]["tool_name"] = json!({"const":"app.other"});
    profile["targets"][0]["hooks"]["tool.after"]["effects"] = json!(["observe"]);
    profile["targets"].as_array_mut().unwrap().push(other);
    let mut doc =
        aw_config::parse_value(include_bytes!("../../aw-config/examples/aw.minimal.yaml")).unwrap();
    doc["spec"]["agents"]["qoder"]["sdk"] = json!({"profile_files":[pin(&file, &profile)]});
    doc["spec"]["providers"]["policy"] = json!({
        "protocol":"aw-provider/v1alpha2", "config":{},
        "transport":{"type":"stdio","location":"agent","argv":["/bin/true"]},
        "timeout_ms":1000,"max_output_bytes":32
    });
    doc["spec"]["events"] = json!({"tool.after":{"enabled":true,"required":true,"steps":[
        {"id":"audit","provider":"policy","operation":"audit","effects":["observe"],
         "on_error":"withhold_result","assurance":"enforce"},
        {"id":"rewrite","provider":"policy","operation":"rewrite","effects":["replace_result"],
         "on_error":"report","assurance":"best_effort"}
    ]}});
    let caps = AdapterCapabilities {
        adapter: "qoder".into(),
        version: "fixture".into(),
        entrypoint: "native".into(),
        post_permission: false,
        events: [(
            "tool.after".into(),
            vec!["observe".into(), "replace_result".into()],
        )]
        .into(),
        failure_actions: [("tool.after".into(), vec!["withhold_result".into()])].into(),
    };
    let native = source_from_adapter(&caps).unwrap();
    let validator = aw_config::Validator::new().unwrap();
    for selectors in [
        json!(["*"]),
        json!(["native:qoder:app.read", "native:qoder:app.other"]),
    ] {
        doc["spec"]["events"]["tool.after"]["steps"][1]["match"] = json!({"tools":selectors});
        let config = validator.parse(&serde_json::to_vec(&doc).unwrap()).unwrap();
        let plan = resolve_configuration(&config, "qoder", std::slice::from_ref(&native)).unwrap();
        let (shadow, steps) = resolve_shadow_preflight(&config, "qoder", &caps).unwrap();
        assert_eq!(shadow, plan);
        assert_eq!(
            plan.coverage().satisfied[0].unavailable_application_tools,
            ["app.read"]
        );
        assert_eq!(steps.len(), 2);
        for (name, rewrite) in [("app.read", false), ("app.other", true)] {
            let event =
                json!({"agent":{"adapter":"qoder"},"tool":{"name":name,"native_name":name}});
            assert!(steps[0].matches_tool(&event));
            assert_eq!(steps[1].matches_tool(&event), rewrite);
            let point = plan.hook_for_tool("tool.after", name).unwrap();
            assert_eq!(point.steps[0].step_id, "audit");
            assert_eq!(point.steps.len(), 1 + usize::from(rewrite));
        }
        let mut forged = serde_json::to_value(&plan).unwrap();
        forged["application_tools"]["tool.after"]["app.read"]["failure_actions"] = json!([]);
        assert!(aw_contracts::hook_plan::ResolvedHookPlan::from_value(forged).is_err());
    }
}
