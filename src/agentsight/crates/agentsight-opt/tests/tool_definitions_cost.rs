use agentsight_opt::atif::AtifTrajectory;
use agentsight_opt::cost::{compute_cost, extract_waste_candidates};
use serde_json::{json, Value};

fn trajectory(agent: Value, steps: Value) -> AtifTrajectory {
    AtifTrajectory::from_json(
        &json!({
            "schema_version": "ATIF-v1.7",
            "agent": agent,
            "steps": steps
        })
        .to_string(),
    )
    .unwrap()
}

fn agent_with_schema(description: String) -> Value {
    json!({"tool_definitions": [{"name": "lookup", "description": description}]})
}

fn reply() -> Value {
    json!({"step_id": 1, "source": "agent", "message": "done"})
}

#[test]
fn absent_and_empty_definitions_cost_zero() {
    for agent in [Value::Null, json!({}), json!({"tool_definitions": []})] {
        let cost = compute_cost(&trajectory(agent, json!([reply()]))).unwrap();
        assert_eq!(cost.calls[0].tool_definitions, 0);
        assert_eq!(cost.headroom.total_input_tok, 0);
    }
}

#[test]
fn schema_only_input_contributes_to_cacheable_prefix_and_ratio() {
    let traj = trajectory(agent_with_schema("x".repeat(12_000)), json!([reply()]));
    let cost = compute_cost(&traj).unwrap();
    let call = &cost.calls[0];

    // Compact schema JSON contributes 36 ASCII characters around the description.
    assert_eq!(call.tool_definitions, 3009);
    assert_eq!(call.system_prompt, 0);
    assert_eq!(call.cacheable, 3009);
    assert_eq!(cost.headroom.total_input_tok, 3009);
    let metrics = extract_waste_candidates(&traj).unwrap().metrics;
    assert_eq!(metrics.m1_prefix_share, 1.0);
}

#[test]
fn only_unmeasured_prompt_tokens_go_to_system_prompt() {
    let mut step = reply();
    step["metrics"] = json!({"prompt_tokens": 4000});
    let cost = compute_cost(&trajectory(
        agent_with_schema("x".repeat(12_000)),
        json!([step]),
    ))
    .unwrap();

    let call = &cost.calls[0];
    assert_eq!(call.tool_definitions, 3009);
    assert_eq!(call.system_prompt, 991);
    assert_eq!(call.cacheable, 4000);
    assert_eq!(cost.headroom.total_input_tok, 4000);
}

#[test]
fn dominant_schema_absorbs_positive_and_negative_rounding_drift() {
    // The two one-token categories both round down at 1009/3011,
    // and both round up at 2003/3011.
    for (prompt, small, schema) in [(1009, 0, 1009), (2003, 1, 2001)] {
        let traj = trajectory(
            agent_with_schema("x".repeat(12_000)),
            json!([
                {"step_id": 1, "source": "system", "message": "rule"},
                {"step_id": 2, "source": "user", "message": "task"},
                {"step_id": 3, "source": "agent", "message": "done", "metrics": {"prompt_tokens": prompt}}
            ]),
        );
        let cost = compute_cost(&traj).unwrap();
        let call = &cost.calls[0];
        assert_eq!(call.system_prompt, small);
        assert_eq!(call.user_messages, small);
        assert_eq!(call.tool_definitions, schema);
        assert_eq!(cost.headroom.total_input_tok, prompt);
    }
}

#[test]
fn snapshots_preserve_the_schema_across_executed_calls() {
    let traj = trajectory(
        agent_with_schema("x".repeat(12_000)),
        json!([
            {"step_id": 1, "source": "system", "message": "rule"},
            {"step_id": 2, "source": "system", "message": "plus"},
            {"step_id": 3, "source": "user", "message": "task"},
            {"step_id": 4, "source": "agent", "message": "copy", "is_copied_context": true,
             "observation": {"results": [{"content": "z".repeat(12_000)}]}},
            {"step_id": 5, "source": "agent", "message": "done"},
            {"step_id": 6, "source": "system", "message": "next", "extra": {"system_prompt_snapshot": true}},
            {"step_id": 7, "source": "agent", "message": "done"},
            {"step_id": 8, "source": "user", "message": "new task", "extra": {"request_context_snapshot": true}},
            {"step_id": 9, "source": "agent", "message": "done"}
        ]),
    );
    let cost = compute_cost(&traj).unwrap();
    let [first, second, third] = cost.calls.as_slice() else {
        panic!("expected three executed calls");
    };

    for call in &cost.calls {
        assert_eq!(call.tool_definitions, 3009);
    }
    assert_eq!(first.system_prompt, 2);
    assert_eq!(first.user_messages, 1);
    assert_eq!(first.assistant_messages, 1);
    assert_eq!(first.tool_results, 3000);
    assert!(first.trimmable > 0);

    assert_eq!(second.system_prompt, 1);
    assert_eq!(second.user_messages, 1);
    assert_eq!(second.assistant_messages, 2);
    assert_eq!(second.tool_results, first.tool_results);
    assert_eq!(second.trimmable, first.trimmable);

    assert_eq!(third.system_prompt, 1);
    assert_eq!(third.user_messages, 2);
    assert_eq!(third.assistant_messages, 0);
    assert_eq!(third.tool_results, 0);
    assert_eq!(third.trimmable, 0);
}

#[test]
fn schema_estimate_accounts_for_cjk_text() {
    let traj = trajectory(agent_with_schema("界".repeat(150)), json!([reply()]));
    let cost = compute_cost(&traj).unwrap();
    // 150 CJK characters at 1.5 chars/token plus the nine-token JSON wrapper.
    assert_eq!(cost.calls[0].tool_definitions, 109);
}
