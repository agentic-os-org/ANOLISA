//! Configuration-level regressions for selectors and command Hook protocols.

use super::{base_document, catalog_capabilities, enable_event, parse_config, CONFIGURATION};
use aw_core::{
    admission::preflight,
    resolver::{
        resolve_configuration, resolve_shadow_preflight, source_from_adapter, ResolveError,
    },
};
use serde_json::json;

#[test]
fn qoder_selectors_at_the_unicode_character_limit_preserve_admission() {
    let caps = catalog_capabilities("qoder");
    let selector = format!("native:qoder:{}", "汉".repeat(256 - "native:qoder:".len()));
    for pointer in [
        "/spec/events/tool.before",
        "/spec/events/tool.before/steps/0",
    ] {
        let mut doc = base_document();
        let tools = json!({"tools": [selector]});
        doc.pointer_mut(pointer).unwrap()["match"] = tools;
        let config = parse_config(&doc);
        let expected = preflight(&config, "qoder", &caps).unwrap();
        let (plan, actual) = resolve_shadow_preflight(&config, "qoder", &caps).unwrap();
        assert_eq!(actual, expected);
        assert_eq!(plan.hook("tool.before").unwrap().steps.len(), 1);

        doc.pointer_mut(pointer).unwrap()["match"]["tools"][0] = json!(format!("{selector}汉"));
        assert!(CONFIGURATION
            .parse(&serde_json::to_vec(&doc).unwrap())
            .is_err());
    }
}

#[test]
fn boolean_hook_replacements_are_invalid_even_with_a_capable_source() {
    let caps = catalog_capabilities("qoder");
    let source = source_from_adapter(&caps).unwrap();
    for (event, effect, on_error) in [
        ("tool.after", "replace_result", "report"),
        ("tool.before", "replace_input", "block"),
    ] {
        assert!(caps.events[event].iter().any(|name| name == effect));
        let mut doc = base_document();
        doc["spec"]["events"][event]["steps"] = json!([{
            "id": "replace", "provider": "boolean", "effects": [effect], "on_error": on_error
        }]);
        for required in [true, false] {
            doc["spec"]["events"][event]["required"] = json!(required);
            for default_protocol in [false, true] {
                let mut policy = doc.clone();
                if default_protocol {
                    policy["spec"]["providers"]["boolean"]
                        .as_object_mut()
                        .unwrap()
                        .remove("protocol");
                }
                let config = parse_config(&policy);
                assert!(matches!(
                    resolve_configuration(&config, "qoder", std::slice::from_ref(&source)),
                    Err(ResolveError::Requirement(
                        "boolean Hooks cannot replace input or results"
                    ))
                ));
            }
        }
    }
}

#[test]
fn mode_off_step_with_tool_selector_on_non_tool_event_matches_preflight() {
    let caps = catalog_capabilities("qoder");
    for explicit_enabled in [None, Some(true)] {
        let mut doc = base_document();
        let mut step = json!({
            "id": "disabled-by-mode",
            "provider": "policy",
            "operation": "check",
            "effects": ["observe"],
            "mode": "off",
            "on_error": "report",
            "match": {"tools": ["native:qoder:read"]},
        });
        if let Some(enabled) = explicit_enabled {
            step["enabled"] = json!(enabled);
        }
        enable_event(&mut doc, "session.start", false, json!([step]));

        let config = parse_config(&doc);
        let expected = preflight(&config, "qoder", &caps).unwrap();
        let (_, actual) = resolve_shadow_preflight(&config, "qoder", &caps).unwrap();
        assert_eq!(actual, expected);

        // Turning the step back on with a tool selector on a non-tool event is
        // rejected at configuration validation.
        for active_mode in ["shadow", "enforce"] {
            doc["spec"]["events"]["session.start"]["steps"][0]["mode"] = json!(active_mode);
            assert!(CONFIGURATION
                .parse(&serde_json::to_vec(&doc).unwrap())
                .is_err());
        }
    }
}

#[test]
fn native_tool_boundaries_skip_mcp_profiles_in_plans_and_admission() {
    use aw_contracts::instrumentation::builtin;
    for (adapter, caps) in super::matrix_capabilities() {
        if adapter == "sdk" {
            continue;
        }
        let native = source_from_adapter(&caps).unwrap();
        let mut doc = base_document();
        let ids = ["mcp.client.python", "mcp.client.ts"];
        doc["spec"]["agents"][&adapter]["sdk"] = json!({"profiles": ids});
        enable_event(&mut doc, "tool.before", true, json!([]));
        let config = parse_config(&doc);
        for id in ids {
            let language = builtin::select([id]).unwrap()[0]
                .source_capability(&adapter, "application")
                .unwrap();
            let sources = [native.clone(), language.clone()];
            let plan = resolve_configuration(&config, &adapter, &sources).unwrap();
            let (shadow, _) = resolve_shadow_preflight(&config, &adapter, &caps).unwrap();
            assert_eq!(plan, shadow);
            let hook = plan.hook("tool.before").unwrap();
            assert_eq!(hook.control_owner.as_ref().unwrap().source_id, adapter);
            assert!(hook.observation_sources.is_empty());
            // The raw solver accepts the capability it is given. Only configured
            // candidate assembly knows that this client duplicates a native boundary.
            let explicit = std::slice::from_ref(&language);
            let requirements = aw_config::requirements::project(&config, &adapter).unwrap();
            assert!(
                aw_core::resolver::resolve(&adapter, &adapter, &requirements, explicit).is_ok()
            );
            assert!(resolve_configuration(&config, &adapter, explicit).is_err());
            assert!(matches!(
                resolve_configuration(&config, &adapter, &[language.clone(), language]),
                Err(ResolveError::SourceSet(
                    "duplicate candidate source identifier"
                ))
            ));
        }
    }
}

#[test]
fn method_profiles_cannot_observe_compaction() {
    use aw_contracts::instrumentation::InstrumentationProfile;

    for runtime in ["python", "js"] {
        let profile = InstrumentationProfile::from_value(json!({
            "version": "aw-instrumentation-profile/v1alpha1",
            "id": "test.compact", "origin": "builtin", "runtime": runtime,
            "package": {"name": "demo", "versions": ">=1"},
            "targets": [{
                "id": "run", "module": "demo", "qualname": "run", "call": "sync",
                "hooks": {"compact.before": {
                    "mode": "observe", "effects": ["observe"], "failure_actions": ["report"]
                }},
                "fields": {}
            }]
        }))
        .unwrap();
        assert!(matches!(
            aw_core::instrumentation::source(&[&profile], "sdk"),
            Err(aw_contracts::Error::Invariant(
                "profile event is outside the SDK instrumentation surface"
            ))
        ));
    }
}

#[test]
fn sdk_application_admits_the_selected_mcp_tool_policy() {
    use aw_core::instrumentation;
    for id in ["mcp.client.python", "mcp.client.ts"] {
        let mut doc = base_document();
        let agent = &mut doc["spec"]["agents"]["sdk"];
        agent["sdk"] = json!({"profiles": [id]});
        let profiles = aw_config::instrumentation::profiles("sdk", agent).unwrap();
        let source = instrumentation::source(&profiles, "sdk").unwrap().unwrap();
        let caps = instrumentation::capabilities(&source);
        let mut offered = serde_json::to_value(&source).unwrap();
        offered["hooks"]["tool.before"]["effects"] =
            json!(["observe", "block", "ask", "replace_input"]);
        let interactive = super::SourceCapability::from_value(offered).unwrap();
        assert!(!instrumentation::capabilities(&interactive).post_permission);
        enable_event(
            &mut doc,
            "tool.before",
            true,
            json!([super::step(
                "rewrite",
                "policy",
                &["replace_input"],
                "block"
            )]),
        );
        enable_event(
            &mut doc,
            "tool.after",
            true,
            json!([super::step(
                "mask",
                "policy",
                &["replace_result"],
                "withhold_result"
            )]),
        );
        let config = parse_config(&doc);
        let plan = resolve_configuration(&config, "sdk", &[]).unwrap();
        let (shadow, _) = resolve_shadow_preflight(&config, "sdk", &caps).unwrap();
        assert_eq!(plan, shadow);
        for event in ["tool.before", "tool.after"] {
            let owner = plan.hook(event).unwrap().control_owner.as_ref().unwrap();
            assert_eq!(owner.source_id, id);
            assert_eq!(owner.kind, source.kind());
        }
    }
}

#[test]
fn optional_replacement_does_not_displace_an_admitted_observer() {
    let mut document = base_document();
    let mut observer = super::step("inspect", "policy", &["observe"], "withhold_result");
    observer["assurance"] = json!("enforce");
    let mut replacement = super::step(
        "compact",
        "policy",
        &["observe", "replace_result"],
        "report",
    );
    replacement["assurance"] = json!("best_effort");
    document["spec"]["events"] = json!({});
    enable_event(
        &mut document,
        "tool.after",
        true,
        json!([observer, replacement]),
    );
    let config = parse_config(&document);
    let mut caps = catalog_capabilities("qoder");
    caps.events
        .insert("tool.after".into(), vec!["observe".into()]);
    caps.failure_actions
        .insert("tool.after".into(), vec!["withhold_result".into()]);
    let source = source_from_adapter(&caps).unwrap();
    let plan = resolve_configuration(&config, "qoder", &[source]).unwrap();
    assert_eq!(
        plan.coverage().satisfied[0].unavailable_optional_steps,
        ["compact"]
    );
    assert!(!plan.coverage().is_complete());
    assert_eq!(plan.hook("tool.after").unwrap().steps[0].step_id, "inspect");
    let actual = preflight(&config, "qoder", &caps).unwrap();
    assert_eq!(actual.len(), 1);
    assert_eq!(actual[0].step_id, "inspect");
    let (_, shadow) = resolve_shadow_preflight(&config, "qoder", &caps).unwrap();
    assert_eq!(actual, shadow);
}
