//! Cooperative Gateway profiles and the pinned approval payload.

use super::{Capabilities, Result};
use serde_json::Value;

pub(crate) fn sdk_routes(source: &str) -> aw_core::routes::RouteOptions<'_> {
    use aw_core::routes::{RouteOptions, SkillCheck};
    RouteOptions {
        events: &[
            "session.start",
            "tool.before",
            "tool.after",
            "turn.stop",
            "session.end",
            "permission.request",
        ],
        include_tool_selectors: true,
        skill_check: SkillCheck::Unsupported,
        ..super::super::sdk_tools::sdk_worker_observed(source)
    }
}

pub(crate) fn validate_sdk(capabilities: &Capabilities) -> Result<()> {
    let mut allowed = crate::deployment::hermes_gateway_sdk(capabilities.version == "0.23.1");
    // Older installed workers only register the lifecycle callbacks they implement.
    for event in ["session.start", "turn.stop", "session.end"] {
        if !capabilities.events.contains_key(event) {
            allowed.events.remove(event);
        }
    }
    if capabilities.post_permission
        || capabilities.version != allowed.version
        || capabilities.events != allowed.events
        || capabilities.failure_actions != allowed.failure_actions
    {
        return Err("unsupported Hermes Gateway SDK capabilities".into());
    }
    Ok(())
}

pub(super) fn approval_fields(
    normalized: &mut Value,
    event: &str,
    tool: &str,
    native: &Value,
) -> Result<()> {
    if let Some(raw) = native.get("raw_input_json") {
        if !matches!(event, "tool.before" | "permission.request")
            || tool != "terminal"
            || !raw.is_string()
            || !native["cwd"]
                .as_str()
                .is_some_and(|cwd| std::path::Path::new(cwd).is_absolute())
        {
            return Err("invalid Hermes approval snapshot".into());
        }
        normalized["tool"]["raw_input_json"] = raw.clone();
        normalized["tool"]["cwd"] = native["cwd"].clone();
        if let Some(reason) = native.get("reason") {
            normalized["tool"]["reason"] = reason.clone();
        }
    }
    Ok(())
}

#[test]
fn gateway_approval_profile_binds_native_identity_and_directory() {
    let profile = crate::deployment::profile("hermes-gateway-approvals", false).unwrap();
    assert!(profile.requires_service);
    let mut caps = profile.capabilities;
    assert!(validate_sdk(&caps).is_ok());
    assert!(caps.events["permission.request"].iter().any(|e| e == "ask"));
    caps.post_permission = true;
    assert!(validate_sdk(&caps).is_err());
    let default = crate::deployment::hermes_gateway_sdk(false);
    assert!(!default.events.contains_key("permission.request"));
    assert!(!default.events["tool.before"].iter().any(|e| e == "ask"));
    let raw = r#"{ "序号": 9007199254740993, "timeout": 1000.5 }"#;
    let ctx = super::NativeContext {
        target: "test".into(),
        instance_id: "instance".into(),
        cwd: "/workspace".into(),
    };
    let payload = serde_json::json!({"hook_event_name":"gateway_approval", "workspace":"/workspace",
        "cwd":"/workspace/subdir", "tool_name":"terminal", "session_id":"one", "raw_input_json":raw,
        "tool_input":serde_json::from_str::<serde_json::Value>(raw).unwrap(), "reason":"confirm",
        "extra":{"tool_call_id":"original", "api_request_id":"api"}});
    use crate::adapter::Adapter;
    let event = super::Hermes
        .normalize(&ctx, "permission.request", &payload)
        .unwrap();
    assert_eq!(crate::input::approval_call_id(&event), "original");
    let mut next = payload.clone();
    next["extra"]["api_request_id"] = "next".into();
    let second = super::Hermes
        .normalize(&ctx, "permission.request", &next)
        .unwrap();
    assert_ne!(event["tool"]["call_id"], second["tool"]["call_id"]);
    assert_eq!(event["tool"]["cwd"], "/workspace/subdir");
    assert_eq!(event["tool"]["raw_input_json"], raw);
    assert_eq!(event["tool"]["reason"], "confirm");
}
