use super::*;

#[test]
fn confirm_requires_an_admitted_before_event_and_empty_config() {
    let mut request = json!({
        "method":"invoke", "request_id":"test", "operation":"confirm", "config":{},
        "event":{"name":"tool.before"}, "allowed_effects":["ask"], "input_digest":"digest"
    });
    let response = respond(&request);
    assert_eq!(response["request_id"], "test");
    assert_eq!(response["input_digest"], "digest");
    assert_eq!(response["effects"][0]["type"], "ask");
    for (field, value) in [
        ("event", json!({"name":"tool.after"})),
        ("operation", json!("other")),
        ("allowed_effects", json!(["observe"])),
        ("config", json!({"enabled":true})),
    ] {
        let original = request[field].take();
        request[field] = value;
        assert_eq!(respond(&request)["status"], "error");
        request[field] = original;
    }
}

#[test]
fn manifest_matches_advertised_operation() {
    let manifest: Value = serde_json::from_str(include_str!("../capabilities.json")).unwrap();
    let binding = &manifest["capabilities"]["shell_approval"]["bindings"][0];
    let description = respond(&json!({"method":"describe"}));
    let operation = &description["operations"][0];
    assert_eq!(manifest["version"], env!("CARGO_PKG_VERSION"));
    assert_eq!(binding["operation"], operation["name"]);
    assert_eq!(binding["effects"], operation["effects"]);
    assert_eq!(binding["event"], operation["events"][0]);
}
