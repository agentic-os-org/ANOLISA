//! Exact release pins in builtin profiles and the public instrumentation schema.

use aw_contracts::{
    canonical,
    instrumentation::{builtin, CallShape, InstrumentationProfile, Origin, SCHEMA_NAME},
    Registry,
};
use serde_json::{json, Value};

#[test]
fn production_mcp_profiles_pin_the_reviewed_async_client_methods() {
    for (id, package, version, module, method) in [
        (
            "mcp.client.python",
            "mcp",
            ">=1.26.0,<=2.3.0",
            "mcp.client.session",
            "ClientSession.call_tool",
        ),
        (
            "mcp.client.ts",
            "@modelcontextprotocol/sdk",
            "==1.32.2",
            "@modelcontextprotocol/sdk/client/index.js",
            "Client.prototype.callTool",
        ),
    ] {
        let profile = builtin::select([id]).unwrap()[0];
        assert_eq!(profile.origin(), Origin::Builtin);
        assert_eq!(profile.package().name(), package);
        assert_eq!(profile.package().versions(), version);
        let [target] = profile.targets() else {
            panic!("one MCP client method per profile")
        };
        assert_eq!(
            (target.module(), target.qualname(), target.call()),
            (module, method, CallShape::Async)
        );
        if id == "mcp.client.python" {
            let pins = target.code_sha256_by_version().unwrap();
            assert_eq!(
                pins.keys().map(String::as_str).collect::<Vec<_>>(),
                ["1.26.0", "1.29.1", "1.30.0", "2.3.0"]
            );
            assert_eq!(pins["1.26.0"], pins["1.29.1"]);
            assert_eq!(pins["1.29.1"], pins["1.30.0"]);
            assert_ne!(pins["1.30.0"], pins["2.3.0"]);
        } else {
            assert!(target.code_sha256().is_some());
        }
        assert_eq!(
            target.field("result").unwrap().path(),
            Some("result.content.0.text")
        );
    }
    assert!(builtin::select(["mcp.client.python", "mcp.client.ts"]).is_err());
}

#[test]
fn release_fingerprint_schema_and_canonical_bytes_agree() {
    let profile = builtin::select(["mcp.client.python"]).unwrap()[0];
    let mut doc = serde_json::to_value(profile).unwrap();
    doc["origin"] = json!("custom");
    let serialized = canonical::bytes(&doc).unwrap();
    let parsed = InstrumentationProfile::parse(&serialized).unwrap();
    assert_eq!(parsed.to_canonical_bytes().unwrap(), serialized);

    let registry = Registry::new().unwrap();
    let digest = "a".repeat(64);
    let too_many: serde_json::Map<_, _> = (0..33).map(|n| (n.to_string(), json!(digest))).collect();
    for pins in [
        json!({}),
        json!({"1.30.0": "abc"}),
        json!({"1.*": digest}),
        json!({"1.2.3.4.5": digest}),
        json!({"2.3.0\n": digest}),
        json!({"1".repeat(129): digest}),
        Value::Object(too_many),
    ] {
        doc["targets"][0]["code_sha256"] = pins;
        assert!(registry.validate(SCHEMA_NAME, &doc).is_err());
        assert!(InstrumentationProfile::from_value(doc.clone()).is_err());
    }
}
