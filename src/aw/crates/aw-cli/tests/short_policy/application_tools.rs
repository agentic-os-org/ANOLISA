//! Offline policy inspection and descriptor-free SDK startup have different admission rules.

use super::{aw, private_dir, validate, write_private, Digest, Value};
use serde_json::json;

fn document() -> Value {
    let mut doc = aw_config::parse_value(include_bytes!(
        "../../../aw-config/examples/aw.minimal.yaml"
    ))
    .unwrap();
    doc["spec"]["execution"]["explicit_hooks"] = json!(true);
    doc["spec"]["agents"]["pi"] = json!({"adapter":"pi","argv":["/bin/true"]});
    doc["spec"]["providers"]["check"] = json!({
        "transport":{"type":"stdio","location":"agent","argv":["/bin/true"]},
        "timeout_ms":1000,"max_output_bytes":32
    });
    doc["spec"]["events"] = json!({"tool.after":{"enabled":true,"required":false,"steps":[{
        "id":"audit","provider":"check","effects":["observe"],"on_error":"report",
        "assurance":"best_effort"
    }]}});
    doc
}

#[test]
fn sdk_target_refuses_unsupported_pi_settings_before_startup() {
    let root = private_dir();
    let config = root.path().join("aw.json");
    let show = |flag: &str, name: &str| {
        aw().args(["config", "show", "--config"])
            .arg(&config)
            .args([flag, name])
            .output()
            .unwrap()
    };
    let mut excluded = document();
    excluded["spec"]["events"]["tool.after"]["steps"][0]["match"] =
        json!({"exclude_tools":["native:pi:download"]});
    let mut hybrid = document();
    hybrid["spec"]["agents"]["pi"]["sdk"] = json!({"profile_files":[{
        "path":root.path().join("unopened.json"), "sha256":"a".repeat(64)
    }]});
    for (doc, reason) in [
        (excluded, "exclude_tools"),
        (hybrid, "hybrid instrumentation"),
    ] {
        write_private(&config, serde_json::to_vec(&doc).unwrap());
        validate(&config);
        assert!(show("--agent", "pi").status.success());
        let rejected = show("--sdk-target", "pi");
        assert!(!rejected.status.success());
        assert!(rejected.stdout.is_empty());
        assert!(String::from_utf8_lossy(&rejected.stderr).contains(reason));
        let unaffected = show("--sdk-target", "qoder");
        assert!(unaffected.status.success());
        let view: Value = serde_json::from_slice(&unaffected.stdout).unwrap();
        assert_eq!(view["target"], "qoder");
        assert_eq!(
            view["tool_policy"]["tool.after"]["best_effort"],
            json!(["*"])
        );
    }
}

#[test]
fn strict_plan_reports_an_optional_application_phase_without_native_fallback() {
    let root = private_dir();
    let config = root.path().join("aw.json");
    let source = root.path().join("native.json");
    let profile = root.path().join("tools.json");
    let mut custom: Value = serde_json::from_slice(include_bytes!(
        "../../../aw-contracts/src/instrumentation/builtin/mcp.client.python.json"
    ))
    .unwrap();
    custom["origin"] = json!("custom");
    custom["id"] = json!("custom.fs");
    custom["package"] = json!({"name":"my-tools","versions":"==1.0.0"});
    let t = &mut custom["targets"][0];
    t["module"] = json!("my_tools");
    t["qualname"] = json!("read_file");
    t["code_sha256"] = json!("b".repeat(64));
    t["fields"] =
        json!({"tool_name":{"const":"app.read"},"input":{"from":"kwarg.arguments","codec":"json"}});
    t["hooks"].as_object_mut().unwrap().remove("tool.after");
    let bytes = serde_json::to_vec(&custom).unwrap();
    write_private(&profile, &bytes);
    let mut doc = document();
    doc["spec"]["agents"]["qoder"]["sdk"] = json!({"profile_files":[{
        "path":profile, "sha256":format!("{:x}",sha2::Sha256::digest(&bytes))
    }]});
    doc["spec"]["events"]["tool.after"]["steps"][0]["match"] =
        json!({"tools":["native:qoder:app.read"]});
    write_private(&config, serde_json::to_vec(&doc).unwrap());
    let native = json!({
        "version":"aw-source-capability/v1alpha1","source_id":"qoder-native","kind":"native",
        "adapter":"qoder","contract":"fixture","entrypoint":"native",
        "hooks":{"tool.after":{"mode":"control","effects":["observe"],"failure_actions":["report"]}}
    });
    write_private(&source, serde_json::to_vec(&native).unwrap());
    let mut plan = aw();
    plan.args(["plan", "--config"])
        .arg(&config)
        .args(["--agent", "qoder", "--source"])
        .arg(&source);
    let normal = plan.output().unwrap();
    assert!(
        normal.status.success(),
        "{}",
        String::from_utf8_lossy(&normal.stderr)
    );
    let strict = plan.arg("--require-complete").output().unwrap();
    assert_eq!(strict.status.code(), Some(1));
    assert_eq!(strict.stdout, normal.stdout);
    let output: Value = serde_json::from_slice(&normal.stdout).unwrap();
    let plan = &output["hook_plan"];
    assert_eq!(plan["hooks"]["tool.after"]["steps"], json!([]));
    assert_eq!(
        plan["coverage"]["satisfied"][0]["unavailable_optional_steps"],
        json!(["audit"])
    );
}
