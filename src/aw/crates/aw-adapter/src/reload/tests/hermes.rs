//! Hermes reload policies and native response delivery.

use super::*;

#[test]
fn hermes_native_json_veto_survives_later_approval() {
    for field in ["action", "decision"] {
        for status in [0, 3] {
            let veto = adopt_step(
                "hermes",
                "tool.before",
                "report",
                HookOutput {
                    exit: NativeExit::Code(status),
                    stdout: serde_json::to_vec(&json!({field:"block","message":"native veto"}))
                        .unwrap(),
                    stderr: vec![],
                },
            )
            .unwrap();
            assert!(matches!(veto.exit, NativeExit::Code(2)));
            let output = combine(
                "hermes",
                vec![
                    veto,
                    HookOutput {
                        exit: NativeExit::Code(0),
                        stdout: br#"{"action":"approve"}"#.to_vec(),
                        stderr: vec![],
                    },
                ],
            )
            .unwrap();
            assert!(matches!(output.exit, NativeExit::Code(2)));
            let value: Value = serde_json::from_slice(&output.stdout).unwrap();
            assert_eq!(value[field], "block");
            assert_eq!(value["message"], "native veto");
        }
    }
}

#[test]
fn hermes_success_keeps_the_submission_json_envelope() {
    let output = combine(
        "hermes",
        vec![HookOutput {
            exit: NativeExit::Code(0),
            stdout: b"{}".to_vec(),
            stderr: vec![],
        }],
    )
    .unwrap();
    assert!(matches!(output.exit, NativeExit::Code(0)));
    assert_eq!(
        serde_json::from_slice::<Value>(&output.stdout).unwrap(),
        json!({})
    );
}

#[test]
fn result_selectors_agree_with_native_bridges_and_keep_both_wire_formats() {
    let cases = include_str!("../../../../../tests/fixtures/tool-selectors.json");
    let cases: Vec<Value> = serde_json::from_str(&cases.replace("ADAPTER", "hermes")).unwrap();
    for case in cases {
        let mut step = steps("tool.after", true).pop().unwrap();
        step.event_tools = serde_json::from_value(case["event_tools"].clone()).unwrap();
        step.step_tools = serde_json::from_value(case["step_tools"].clone()).unwrap();
        let policy = ResultPolicy::from(&step);
        assert_eq!(
            policy.selects("hermes", case["name"].as_str().unwrap()),
            case["selected"],
            "{case}"
        );
        assert_eq!(
            json!(policy),
            json!({"event_tools":case["event_tools"],
            "step_tools":case["step_tools"], "replaces_result":true})
        );
        let mut hook = json!({"step":"keep"});
        policy.write_flat(&mut hook);
        assert_eq!(
            hook,
            json!({"step":"keep", "event_tools":case["event_tools"],
            "step_tools":case["step_tools"], "replace_result":true})
        );
    }
}

#[test]
fn hermes_result_policy_tracks_the_active_step_and_both_selectors() {
    let mut selected = steps("tool.after", true);
    selected[2].event_tools = vec!["native:hermes:terminal".into()];
    selected[2].step_tools = vec!["terminal".into(), "read_file".into()];
    let plan = plan(&document("hermes"), "target", &selected, "tool.after").unwrap();
    let restored: Plan = serde_json::from_value(serde_json::to_value(plan).unwrap()).unwrap();
    let policies: Vec<_> = restored
        .groups
        .iter()
        .flatten()
        .map(|step| step.result_policy.as_ref().unwrap())
        .collect();
    assert!(!policies[0].replaces_result);
    assert!(policies[2].replaces_result);
    assert!(policies[2].selects("hermes", "terminal"));
    assert!(!policies[2].selects("hermes", "read_file"));
    assert!(policies[2].selects("hermes", "tool_call"));
}

#[test]
fn hermes_skill_plan_selects_only_matching_checks_and_preserves_budget() {
    let mut value = document("hermes");
    value["spec"]["execution"]["default_event_budget_ms"] = json!(55000);
    let mut selected = steps("tool.before", false);
    for step in &mut selected {
        step.execution = StepExecution::Provider {
            operation: "check_skill".into(),
            effects: vec!["observe".into(), "block".into()],
        };
        step.step_tools = vec!["native:hermes:skill_view".into()];
    }
    assert_eq!(
        plan(&value, "target", &[], "tool.before")
            .unwrap()
            .skill_check,
        None
    );
    let report = plan(&value, "target", &selected, "tool.before").unwrap();
    assert_eq!(report.skill_check.as_deref(), Some("report"));
    assert_eq!(report.budget_ms, 55000);
    selected[0].on_error = "block".into();
    assert_eq!(
        plan(&value, "target", &selected, "tool.before")
            .unwrap()
            .skill_check
            .as_deref(),
        Some("block")
    );
    selected[0].step_tools = vec!["native:hermes:terminal".into()];
    assert_eq!(
        plan(&value, "target", &selected, "tool.before")
            .unwrap()
            .skill_check
            .as_deref(),
        Some("report")
    );
    value["spec"]["execution"]["default_event_budget_ms"] = json!(55001);
    assert!(plan(&value, "target", &selected, "tool.before").is_err());
}

#[test]
fn hermes_before_plan_projects_selectors_assurance_and_shadow_tools() {
    let mut value = document("hermes");
    let empty = plan(&value, "target", &[], "tool.before").unwrap();
    assert!(empty.groups.is_empty());
    assert!(empty.shadow.is_none());

    let mut enforced = steps("tool.before", false).pop().unwrap();
    enforced.step_id = "scan".into();
    enforced.on_error = "block".into();
    enforced.step_tools = vec!["native:hermes:terminal".into()];
    let plan_enforced = plan(&value, "target", &[enforced.clone()], "tool.before").unwrap();
    let policy = plan_enforced.groups[0][0].result_policy.as_ref().unwrap();
    assert!(!policy.best_effort);
    assert!(policy.selects("hermes", "terminal"));
    assert!(!policy.selects("hermes", "write_file"));
    assert!(plan_enforced.shadow.is_none());

    let mut best_effort = enforced.clone();
    best_effort.assurance = Some("best_effort".into());
    best_effort.on_error = "report".into();
    let plan_best_effort = plan(&value, "target", &[best_effort], "tool.before").unwrap();
    assert!(
        plan_best_effort.groups[0][0]
            .result_policy
            .as_ref()
            .unwrap()
            .best_effort
    );

    let mut shadow_step = enforced.clone();
    shadow_step.step_id = "shadow".into();
    shadow_step.on_error = "report".into();
    shadow_step.step_tools = vec!["native:hermes:write_file".into()];
    value["spec"]["events"]["tool.before"] = json!({
        "enabled": true,
        "steps": [{"id": "scan", "mode": "enforce"}, {"id": "shadow", "mode": "shadow"}]
    });
    let mixed = plan(
        &value,
        "target",
        &[enforced, shadow_step.clone()],
        "tool.before",
    )
    .unwrap();
    assert_eq!(mixed.groups.len(), 1);
    assert!(
        !mixed.groups[0][0]
            .result_policy
            .as_ref()
            .unwrap()
            .best_effort
    );
    assert_eq!(
        mixed.shadow,
        Some(json!({
            "event_tools": ["*"],
            "step_tools": ["native:hermes:write_file"],
            "only": false
        }))
    );

    let shadow_only = plan(&value, "target", &[shadow_step], "tool.before").unwrap();
    assert_eq!(
        shadow_only.shadow,
        Some(json!({
            "event_tools": ["*"],
            "step_tools": ["native:hermes:write_file"],
            "only": true
        }))
    );
}
