//! Configuration validation checks declarations without opening profile files.

use serde_json::{json, Value};

#[test]
fn custom_profile_files_are_bounded_declarations_for_application_owned_tools() {
    let validator = aw_config::Validator::new().unwrap();
    let parse = |doc: &Value| validator.parse(&serde_json::to_vec(doc).unwrap());
    let mut doc = aw_config::parse_value(include_bytes!("../examples/aw.minimal.yaml")).unwrap();
    let file = json!({"path":"/does-not-exist/tools.json","sha256":"a".repeat(64)});
    doc["spec"]["agents"] = json!({"app":{"adapter":"sdk","argv":["app"],
        "sdk":{"profile_files":[file]}}});
    assert!(parse(&doc).is_ok());
    for invalid in [
        json!([]),
        json!([{"path":"relative.json","sha256":"a".repeat(64)}]),
        json!([{"path":"/tools.json","sha256":"A".repeat(64)}]),
        json!([file,{"path":"/does-not-exist/tools.json","sha256":"b".repeat(64)}]),
        json!([file,{"path":"/second.json","sha256":"a".repeat(64)}]),
    ] {
        doc["spec"]["agents"]["app"]["sdk"]["profile_files"] = invalid;
        assert!(parse(&doc).is_err());
    }
    let many: Vec<_> = (0..16)
        .map(|i| json!({"path":format!("/profiles/{i}.json"), "sha256":format!("{i:064x}")}))
        .collect();
    doc["spec"]["agents"]["app"]["sdk"] =
        json!({"profile_files":many, "profiles":["mcp.client.python"]});
    assert!(parse(&doc).is_err());
    doc["spec"]["agents"]["app"]["sdk"] = json!({"profile_files":[file]});
    // Only admission opens the file and verifies the concrete cutpoints.
    doc["spec"]["agents"]["app"]["adapter"] = json!("qwenpaw");
    assert!(parse(&doc).is_ok());
}
