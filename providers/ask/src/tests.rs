use super::*;

#[test]
fn confirm_requires_an_admitted_before_event_and_empty_config() {
    let request = json!({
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
        let mut invalid = request.clone();
        invalid[field] = value;
        assert_eq!(respond(&invalid)["status"], "error");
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

#[test]
fn stateless_confirm_keeps_release_disabled() {
    let protocol = Protocol::new().unwrap();
    let request = json!({"api_version":VERSION,"method":"describe","request_id":"discovery"});
    let checked = protocol
        .parse_request(&serde_json::to_vec(&request).unwrap())
        .unwrap();
    let description = respond(&request);
    assert!(description.get("approval_release").is_none());
    let reply = protocol
        .check_response(&checked, &serde_json::to_vec(&description).unwrap())
        .unwrap();
    assert!(matches!(reply, aw_provider::Reply::Description(d) if !d.approval_release()));
    assert_eq!(
        respond(&json!({"method":"approval_release","config":{}}))["status"],
        "error"
    );
}
