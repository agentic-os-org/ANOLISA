//! Application-owned Toolkit/Driver approval profile.
use super::{Capabilities, Result};
use serde_json::{json, Value};

const PROFILE: &str = "2.2.2.post1/agentscope-2.0.10";

pub(crate) fn approval_routes(_: &str) -> aw_core::routes::RouteOptions<'static> {
    aw_core::routes::RouteOptions {
        events: &["tool.before", "permission.request"],
        ..super::route_options(false)
    }
}

pub(crate) fn approval_capabilities() -> Capabilities {
    let mut caps = crate::adapter::catalog::QWENPAW.capabilities(PROFILE, "app-tool-approvals");
    caps.events.clear();
    crate::deployment::set_approval_only_effects(&mut caps);
    caps
}

pub(crate) fn validate_approvals(caps: &Capabilities) -> Result<()> {
    if caps.events.contains_key("model.before_request")
        && (caps.version != "2.2.2.post1" || caps.entrypoint != "app")
    {
        return Err("QwenPaw model checks require the 2.2.2.post1 resident App".into());
    }
    let interactive = caps.events.contains_key("permission.request")
        || caps.events.values().flatten().any(|effect| effect == "ask");
    if interactive || caps.entrypoint == "app-tool-approvals" {
        let ceiling = approval_capabilities();
        if caps.entrypoint != ceiling.entrypoint
            || caps.version != PROFILE
            || caps.post_permission
            || !caps.failure_actions.is_empty()
            || caps.events.iter().any(|(name, effects)| {
                ceiling
                    .events
                    .get(name)
                    .is_none_or(|allowed| effects.iter().any(|effect| !allowed.contains(effect)))
            })
        {
            return Err("unsupported QwenPaw approval profile".into());
        }
    }
    Ok(())
}

pub(super) fn snapshot(event: &str, native: &Value, normalized: &mut Value) -> Result<()> {
    if native.get("raw_input_json").is_none() && event != "permission.request" {
        return Ok(());
    }
    let raw = native["tool_call"]["input"]
        .as_str()
        .ok_or("missing QwenPaw tool input")?;
    if native.get("raw_input_json") != Some(&json!(raw)) || native.get("aw_invocation_id").is_some()
    {
        return Err("QwenPaw approval requires the original model call".into());
    }
    normalized["tool"]["raw_input_json"] = json!(raw);
    normalized["tool"]["cwd"] = native
        .get("cwd")
        .ok_or("missing QwenPaw approval cwd")?
        .clone();
    if let Some(reason) = native.get("reason") {
        normalized["tool"]["reason"] = reason.clone();
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prompt_admission_intersects_active_event_and_step_selectors() {
        let caps = approval_capabilities();
        let step = json!({"id":"review","provider":"p","on_error":"block","effects":["ask"],
            "match":{"tools":["native:qwenpaw:b"]}});
        let mut doc = json!({"spec":{"agents":{"app":{"adapter":"qwenpaw"}},
            "execution":{"default_event_budget_ms":5000},"events":{
                "permission.request":{"enabled":true,"match":{"tools":["native:qwenpaw:a"]},"steps":[]},
                "tool.before":{"enabled":true,"steps":[step.clone()]}}}});
        let check = |doc: &Value| {
            let requirements = aw_config::requirements::project_document(doc, "app").unwrap();
            crate::select(&caps.adapter)
                .unwrap()
                .validate_approval_scope(&requirements)
        };
        assert!(check(&doc).is_ok());
        doc["spec"]["events"]["permission.request"]["match"]["tools"] = json!(["native:qwenpaw:*"]);
        assert!(check(&doc).is_err());
        doc["spec"]["events"]["tool.before"]["steps"][0]["mode"] = json!("shadow");
        assert!(check(&doc).is_ok());
        doc["spec"]["events"]["permission.request"]["enabled"] = json!(false);
        doc["spec"]["events"]["tool.before"]["steps"] = json!([step.clone(), step]);
        assert!(check(&doc).is_err());
        doc["spec"]["events"]["tool.before"]["steps"][1]["match"]["tools"] =
            json!(["native:qwenpaw:a"]);
        assert!(check(&doc).is_ok());
    }

    #[test]
    fn ask_requires_the_pinned_application_presenter_profile() {
        let caps = crate::deployment::profile("qwenpaw-tool-approvals", false)
            .unwrap()
            .capabilities;
        assert!(validate_approvals(&caps).is_ok());
        assert!(!caps.post_permission);
        for event in ["permission.request", "tool.before"] {
            assert_eq!(caps.events[event], ["observe", "block", "ask"]);
        }
        let mut unsupported = caps.clone();
        unsupported.version = "2.1.0".into();
        assert!(validate_approvals(&unsupported).is_err());
        unsupported = caps.clone();
        unsupported.post_permission = true;
        assert!(validate_approvals(&unsupported).is_err());
        unsupported = caps;
        unsupported.entrypoint = "app".into();
        assert!(validate_approvals(&unsupported).is_err());
        let ordinary = crate::deployment::profile("qwenpaw-installed-native-hooks", false)
            .unwrap()
            .capabilities;
        assert!(!ordinary.events.contains_key("permission.request"));
        assert!(!ordinary.events["tool.before"].contains(&"ask".into()));
    }
}
