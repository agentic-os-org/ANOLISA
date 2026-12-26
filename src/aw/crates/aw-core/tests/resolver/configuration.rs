//! Configuration-level regressions for selectors and command Hook protocols.

use super::{
    base_document, catalog_capabilities, enable_event, parse_config, reason, step, CONFIGURATION,
};
use aw_core::{
    admission::{preflight, validate_target, AdapterCapabilities},
    resolver::{
        resolve_configuration, resolve_shadow_preflight, source_from_adapter, ResolveError,
    },
};
use serde_json::{json, Value};

const BOOLEAN_REPLACEMENT: &str = "boolean Hooks cannot replace input or results";
const RESULT_ORDER: &str = "result replacement must be the last applicable enabled event step";

fn optional_boolean_replacement() -> Value {
    json!({"id":"hook","provider":"boolean","effects":["replace_result"],
        "assurance":"best_effort","on_error":"report"})
}

fn check_optional_results(caps: &AdapterCapabilities) {
    let mut doc = base_document();
    doc["spec"]["events"]["tool.before"] = json!({"enabled":false,"steps":[]});
    let mut observe = optional_boolean_replacement();
    observe["effects"] = json!(["observe"]);
    let mut replace = step("replace", "policy", &["replace_result"], "report");
    replace["assurance"] = json!("best_effort");
    let mut second = replace.clone();
    second["id"] = json!("second");

    for (steps, expected) in [
        (json!([observe]), Ok(0)),
        (json!([replace]), Ok(0)),
        (json!([replace, second]), Ok(0)),
        (json!([replace, observe]), Err(RESULT_ORDER)),
    ] {
        enable_event(&mut doc, "tool.after", false, steps);
        check_preflight(&doc, caps, expected);
    }
    enable_event(
        &mut doc,
        "tool.after",
        false,
        json!([optional_boolean_replacement()]),
    );
    doc["spec"]["providers"]["boolean"]
        .as_object_mut()
        .unwrap()
        .remove("protocol");
    check_preflight(&doc, caps, Err(BOOLEAN_REPLACEMENT));
    doc["spec"]["providers"]["boolean"]["protocol"] = json!("aw-hook/v1alpha1");
    check_preflight(&doc, caps, Err(BOOLEAN_REPLACEMENT));
}

fn check_preflight(doc: &Value, caps: &AdapterCapabilities, expected: Result<usize, &str>) {
    let config = parse_config(doc);
    let target = &caps.adapter;
    assert_eq!(
        validate_target(&config, target).map_err(reason),
        expected.map(|_| ())
    );
    let active = preflight(&config, target, caps).map_err(reason);
    let shadow = resolve_shadow_preflight(&config, target, caps).map_err(reason);
    assert_eq!(active.map(|steps| steps.len()), expected);
    assert_eq!(shadow.map(|(_, steps)| steps.len()), expected);
}

#[test]
fn agentscope_factory_approvals_check_replacements_before_skipping_gaps() {
    let mut caps = catalog_capabilities("agentscope");
    caps.version = "factory-approvals/2.0.6".into();
    caps.entrypoint = "factory".into();
    caps.events = ["permission.request", "tool.before"]
        .map(|event| {
            (
                event.into(),
                vec!["observe".into(), "block".into(), "ask".into()],
            )
        })
        .into();
    check_optional_results(&caps);
}

#[test]
fn openclaw_approvals_with_input_replacement_check_results_before_skipping_gaps() {
    let mut caps = catalog_capabilities("openclaw");
    caps.version = "2026.9.6".into();
    caps.entrypoint = "gateway-exec-approvals".into();
    caps.events = [(
        "tool.before".into(),
        vec![
            "observe".into(),
            "block".into(),
            "replace_input".into(),
            "ask".into(),
        ],
    )]
    .into();
    check_optional_results(&caps);
}

#[test]
fn optional_boolean_replacement_cannot_hide_behind_an_admitted_observer() {
    let mut caps = catalog_capabilities("qoder");
    caps.events
        .insert("tool.after".into(), vec!["observe".into()]);
    let mut doc = base_document();
    let mut observer = step("inspect", "policy", &["observe"], "report");
    observer["assurance"] = json!("enforce");
    enable_event(
        &mut doc,
        "tool.after",
        true,
        json!([observer, optional_boolean_replacement()]),
    );
    check_preflight(&doc, &caps, Err(BOOLEAN_REPLACEMENT));
}

#[test]
fn projected_requirements_precede_step_capability_checks_across_events() {
    let mut caps = catalog_capabilities("qoder");
    caps.events
        .insert("input.submit".into(), vec!["observe".into()]);
    let mut doc = base_document();
    enable_event(
        &mut doc,
        "input.submit",
        true,
        json!([step("deny", "policy", &["block"], "block")]),
    );
    enable_event(
        &mut doc,
        "tool.after",
        false,
        json!([optional_boolean_replacement()]),
    );
    check_preflight(&doc, &caps, Err(BOOLEAN_REPLACEMENT));

    caps.events.remove("input.submit");
    let config = parse_config(&doc);
    let missing = "Adapter evidence lacks an enabled event";
    assert_eq!(
        reason(preflight(&config, "qoder", &caps).unwrap_err()),
        missing
    );
    assert_eq!(
        reason(resolve_shadow_preflight(&config, "qoder", &caps).unwrap_err()),
        missing
    );
}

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
fn sdk_language_sources_cannot_dispatch_best_effort_native_steps() {
    use aw_core::{instrumentation, resolver::CoverageGapReason::UnsupportedNativeStep};

    for profile in ["mcp.client.python", "mcp.client.ts"] {
        let mut doc = base_document();
        let agent = &mut doc["spec"]["agents"]["sdk"];
        agent["sdk"] = json!({"profiles": [profile]});
        let profiles = aw_config::instrumentation::profiles("sdk", agent).unwrap();
        let source = instrumentation::source(&profiles, "sdk").unwrap().unwrap();
        let caps = instrumentation::capabilities(&source);
        assert!(caps.events.contains_key("tool.before"));
        doc["spec"]["events"] = json!({});
        for required in [true, false] {
            enable_event(
                &mut doc,
                "tool.before",
                required,
                json!([{
                    "id":"local","provider":"native","native":{},
                    "assurance":"best_effort","on_error":"report"
                }]),
            );
            let config = parse_config(&doc);
            let plan = resolve_configuration(&config, "sdk", &[]);
            if required {
                assert!(matches!(
                    plan,
                    Err(ResolveError::UnsatisfiedRequired {
                        reason: UnsupportedNativeStep,
                        ..
                    })
                ));
            } else {
                let plan = plan.unwrap();
                assert!(plan.hook("tool.before").is_none());
                assert_eq!(plan.coverage().gaps[0].reason, UnsupportedNativeStep);
            }
            let expected = "native hook step is required";
            assert_eq!(
                reason(preflight(&config, "sdk", &caps).unwrap_err()),
                expected
            );
            assert_eq!(
                reason(resolve_shadow_preflight(&config, "sdk", &caps).unwrap_err()),
                expected
            );
        }
    }
}

#[test]
fn optional_native_step_keeps_the_sdk_owner_of_an_enforced_step() {
    let mut doc = base_document();
    doc["spec"]["events"] = json!({});
    let mut observer = step("inspect", "policy", &["observe"], "report");
    observer["assurance"] = json!("enforce");
    let native = json!({
        "id":"optional-native","provider":"native","native":{},
        "assurance":"best_effort","on_error":"report"
    });
    enable_event(&mut doc, "tool.before", true, json!([observer, native]));

    for profile in ["mcp.client.python", "mcp.client.ts"] {
        doc["spec"]["agents"]["sdk"]["sdk"] = json!({"profiles": [profile]});
        let plan = resolve_configuration(&parse_config(&doc), "sdk", &[]).unwrap();
        let hook = plan.hook("tool.before").unwrap();
        assert!(hook.required);
        assert_eq!(hook.steps.len(), 1);
        assert_eq!(hook.steps[0].step_id, "inspect");
        assert_eq!(hook.steps[0].dispatch_owner, profile);
        assert_eq!(
            plan.coverage().satisfied[0].unavailable_optional_steps,
            ["optional-native"]
        );
    }
}

#[test]
fn required_event_keeps_its_owner_when_optional_effects_are_unavailable() {
    let mut doc = base_document();
    doc["spec"]["events"] = json!({});
    let mut replacement = step("replace", "policy", &["replace_result"], "report");
    replacement["assurance"] = json!("best_effort");
    enable_event(&mut doc, "tool.after", true, json!([replacement]));
    let config = parse_config(&doc);
    let mut caps = catalog_capabilities("qoder");
    let active = preflight(&config, "qoder", &caps).unwrap();
    let (plan, shadow) = resolve_shadow_preflight(&config, "qoder", &caps).unwrap();
    assert_eq!(active, shadow);
    assert_eq!(active.len(), 1);
    assert_eq!(plan.hook("tool.after").unwrap().steps[0].step_id, "replace");

    caps.events
        .insert("tool.after".into(), vec!["observe".into()]);
    let active = preflight(&config, "qoder", &caps).unwrap();
    let (plan, shadow) = resolve_shadow_preflight(&config, "qoder", &caps).unwrap();
    assert_eq!(active, shadow);
    assert!(active.is_empty());
    let hook = plan.hook("tool.after").unwrap();
    assert!(hook.required);
    assert_eq!(hook.dispatch_owner().unwrap().source_id, "qoder");
    assert!(hook.steps.is_empty());
    assert_eq!(
        plan.coverage().satisfied[0].unavailable_optional_steps,
        ["replace"]
    );

    doc["spec"]["events"]["tool.after"]["required"] = json!(false);
    let (optional, _) = resolve_shadow_preflight(&parse_config(&doc), "qoder", &caps).unwrap();
    assert_eq!(
        optional.coverage().gaps[0].status,
        super::CoverageGapStatus::Degraded
    );

    caps.events.remove("tool.after");
    let missing = "Adapter evidence lacks an enabled event";
    assert_eq!(
        reason(preflight(&config, "qoder", &caps).unwrap_err()),
        missing
    );
    assert_eq!(
        reason(resolve_shadow_preflight(&config, "qoder", &caps).unwrap_err()),
        missing
    );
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

#[test]
fn ordinary_best_effort_steps_keep_the_original_plan_shape() {
    let mut doc = base_document();
    doc["spec"]["agents"]["sdk"]["sdk"] = json!({"profiles":["mcp.client.python"]});
    doc["spec"]["events"] = json!({});
    let mut optional = step("audit", "policy", &["observe"], "report");
    optional["assurance"] = json!("best_effort");
    enable_event(&mut doc, "tool.after", false, json!([optional]));
    let config = parse_config(&doc);
    let native = source_from_adapter(&catalog_capabilities("qoder")).unwrap();
    for (target, sources) in [("qoder", std::slice::from_ref(&native)), ("sdk", &[][..])] {
        let plan = resolve_configuration(&config, target, sources).unwrap();
        let value = serde_json::to_value(&plan).unwrap();
        assert!(value.get("application_tools").is_none());
        assert!(value["coverage"]["satisfied"][0]
            .get("unavailable_application_tools")
            .is_none());
        let steps = &value["hooks"]["tool.after"]["steps"];
        assert_eq!(steps[0]["step_id"], "audit");
        assert!(steps[0].get("best_effort").is_none());
        assert!(steps[0].get("exclude_tools").is_none());
        assert_eq!(
            aw_contracts::hook_plan::ResolvedHookPlan::from_value(value).unwrap(),
            plan
        );
    }
}
