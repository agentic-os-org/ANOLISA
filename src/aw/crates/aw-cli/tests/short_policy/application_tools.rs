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

fn custom_profile(js: bool) -> Value {
    let bytes: &[u8] = if js {
        include_bytes!("../../../aw-contracts/src/instrumentation/builtin/mcp.client.ts.json")
    } else {
        include_bytes!("../../../aw-contracts/src/instrumentation/builtin/mcp.client.python.json")
    };
    let mut custom: Value = serde_json::from_slice(bytes).unwrap();
    custom["origin"] = json!("custom");
    custom["id"] = json!("custom.fs");
    custom["package"] = json!({"name":"my-tools","versions":"==1.0.0"});
    let t = &mut custom["targets"][0];
    t["module"] = json!(if js { "my-tools/index.js" } else { "my_tools" });
    t["qualname"] = json!("read_file");
    t["code_sha256"] = json!("b".repeat(64));
    t["fields"]["tool_name"] = json!({"const":"app.read"});
    custom
}

fn plan(mut doc: Value, custom: &Value) -> (std::process::Output, std::process::Output) {
    let root = private_dir();
    let config = root.path().join("aw.json");
    let source = root.path().join("native.json");
    let profile = root.path().join("tools.json");
    let bytes = serde_json::to_vec(custom).unwrap();
    write_private(&profile, &bytes);
    doc["spec"]["agents"]["qoder"]["sdk"] = json!({"profile_files":[{
        "path":profile, "sha256":format!("{:x}",sha2::Sha256::digest(&bytes))
    }]});
    write_private(&config, serde_json::to_vec(&doc).unwrap());
    let native = json!({
        "version":"aw-source-capability/v1alpha1","source_id":"qoder-native","kind":"native",
        "adapter":"qoder","contract":"fixture","entrypoint":"native",
        "hooks":{
            "tool.before":{"mode":"control","effects":["observe","block"],"failure_actions":["report","block"]},
            "tool.after":{"mode":"control","effects":["observe","replace_result"],"failure_actions":["report"]}
        }
    });
    write_private(&source, serde_json::to_vec(&native).unwrap());
    let mut command = aw();
    command
        .args(["plan", "--config"])
        .arg(&config)
        .args(["--agent", "qoder", "--source"])
        .arg(&source);
    (
        command.output().unwrap(),
        command.arg("--require-complete").output().unwrap(),
    )
}

fn incomplete(doc: Value, custom: &Value) -> Value {
    let (normal, strict) = plan(doc, custom);
    assert!(
        normal.status.success(),
        "{}",
        String::from_utf8_lossy(&normal.stderr)
    );
    assert_eq!(strict.status.code(), Some(1));
    assert_eq!(strict.stdout, normal.stdout);
    let output: Value = serde_json::from_slice(&normal.stdout).unwrap();
    assert_eq!(output["hook_plan"]["coverage"]["gaps"], json!([]));
    output["hook_plan"].clone()
}

#[test]
fn strict_plan_reports_an_optional_application_phase_without_native_fallback() {
    let mut custom = custom_profile(false);
    let target = &mut custom["targets"][0];
    target["fields"].as_object_mut().unwrap().remove("result");
    target["hooks"]
        .as_object_mut()
        .unwrap()
        .remove("tool.after");
    let mut doc = document();
    doc["spec"]["events"]["tool.after"]["steps"][0]["match"] =
        json!({"tools":["native:qoder:app.read"]});
    let plan = incomplete(doc, &custom);
    assert_eq!(plan["hooks"]["tool.after"]["steps"], json!([]));
    assert_eq!(
        plan["coverage"]["satisfied"][0]["unavailable_optional_steps"],
        json!(["audit"])
    );
}

#[test]
fn distinct_functions_cannot_share_an_application_tool_name_across_phases() {
    for js in [false, true] {
        let mut custom = custom_profile(js);
        let first = &mut custom["targets"][0];
        let mut second = first.clone();
        first["fields"].as_object_mut().unwrap().remove("result");
        first["hooks"].as_object_mut().unwrap().remove("tool.after");
        second["id"] = json!("read-two");
        second["qualname"] = json!("read_file_2");
        second["hooks"]
            .as_object_mut()
            .unwrap()
            .remove("tool.before");
        custom["targets"].as_array_mut().unwrap().push(second);
        let mut doc = document();
        doc["spec"]["events"]["tool.before"] = json!({"enabled":true,"required":true,"steps":[{
            "id":"check","provider":"check","effects":["block"],"on_error":"block"
        }]});
        doc["spec"]["events"]["tool.after"]["steps"][0]["assurance"] = json!("enforce");
        let (normal, strict) = plan(doc, &custom);
        for output in [normal, strict] {
            assert_eq!(output.status.code(), Some(1));
            assert!(output.stdout.is_empty());
            assert!(String::from_utf8_lossy(&output.stderr).contains("duplicate application tool"));
        }
    }
}

#[test]
fn optional_rewrite_keeps_the_application_audit_and_other_tools() {
    for js in [false, true] {
        let mut custom = custom_profile(js);
        let after = &mut custom["targets"][0]["hooks"]["tool.after"];
        after["effects"] = json!(["observe"]);
        after["failure_actions"] = json!(["report"]);
        let mut doc = document();
        doc["spec"]["providers"]["check"]["protocol"] = json!("aw-provider/v1alpha2");
        doc["spec"]["providers"]["check"]["config"] = json!({});
        doc["spec"]["events"]["tool.after"]["steps"] = json!([
            {"id":"audit","provider":"check","operation":"invoke","effects":["observe"],
             "on_error":"report","assurance":"enforce"},
            {"id":"rewrite","provider":"check","operation":"invoke","effects":["replace_result"],
             "on_error":"report","assurance":"best_effort"}
        ]);
        for only_app in [false, true] {
            if only_app {
                doc["spec"]["events"]["tool.after"]["steps"][1]["match"] =
                    json!({"tools":["native:qoder:app.read"]});
            }
            let value = incomplete(doc.clone(), &custom);
            let coverage = &value["coverage"]["satisfied"][0];
            if only_app {
                assert_eq!(coverage["unavailable_optional_steps"], json!(["rewrite"]));
            } else {
                assert!(coverage.get("unavailable_optional_steps").is_none());
                assert_eq!(
                    coverage["unavailable_application_tools"],
                    json!(["app.read"])
                );
            }
            let plan = aw_contracts::hook_plan::ResolvedHookPlan::from_value(value).unwrap();
            let app = plan.hook_for_tool("tool.after", "app.read").unwrap();
            assert_eq!(app.steps.len(), 1);
            assert_eq!(app.steps[0].step_id, "audit");
            assert_eq!(app.steps[0].dispatch_owner, "custom.fs");
            let native = plan.hook_for_tool("tool.after", "Bash").unwrap();
            assert_eq!(native.steps.len(), if only_app { 1 } else { 2 });
        }
        doc["spec"]["events"]["tool.after"]["steps"][1]["assurance"] = json!("enforce");
        assert!(!plan(doc, &custom).0.status.success());
    }
}
