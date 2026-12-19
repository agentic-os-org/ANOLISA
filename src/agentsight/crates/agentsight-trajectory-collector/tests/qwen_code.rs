use std::fs;
use std::path::Path;

use agentsight_trajectory_collector::{
    scan_once, CollectorConfig, TrajectoryMaintenancePolicy, TrajectoryStore,
};
use serde_json::{json, Value};

fn event(uuid: &str, parent: Option<&str>, kind: &str, parts: Value) -> Value {
    json!({
        "uuid": uuid, "parentUuid": parent, "sessionId": "demo",
        "timestamp": "2026-01-01T00:00:00Z", "type": kind,
        "cwd": "/workspace/docs+demo", "version": "0.29.7",
        "message": {"role": if kind == "assistant" { "model" } else { "user" }, "parts": parts}
    })
}

fn write_events(path: &Path, events: &[Value]) {
    fs::create_dir_all(path.parent().unwrap()).unwrap();
    let mut data = events
        .iter()
        .map(Value::to_string)
        .collect::<Vec<_>>()
        .join("\n");
    data.push_str("\n{\"uuid\":");
    fs::write(path, data).unwrap();
}

#[test]
fn collects_only_active_qwen_branch_and_discovered_subagents() {
    let root = std::env::temp_dir().join(format!("agentsight-qwen-code-{}", std::process::id()));
    fs::create_dir(&root).unwrap();
    let projects = root.join(".qwen/projects");
    let project = projects.join("-workspace-docs-demo");
    let main = project.join("chats/demo.jsonl");
    let user = event("u", None, "user", json!([{"text":"Inspect this branch"}]));
    let mut thinking = event(
        "a",
        Some("u"),
        "assistant",
        json!([{"text":"check files","thought":true}]),
    );
    thinking["model"] = json!("qwen-fixture");
    thinking["usageMetadata"] = json!({"promptTokenCount":30,"candidatesTokenCount":1});
    let mut calling = event(
        "a",
        Some("u"),
        "assistant",
        json!([
            {"text":"I will inspect it"},
            {"functionCall":{"id":"read-1","name":"read_file","args":{"file_path":"notes.md"}}}
        ]),
    );
    calling["usageMetadata"] = json!({
        "promptTokenCount":60,"cachedContentTokenCount":20,
        "candidatesTokenCount":3,"thoughtsTokenCount":2
    });
    let mut result = event(
        "r",
        Some("a"),
        "tool_result",
        json!([
            {"functionResponse":{"name":"read_file","response":{"error":"missing notes"}}},
            {"text":"tool output notice"}
        ]),
    );
    result["toolCallResult"] = json!({"callId":"read-1","status":"error"});
    let mut artifact = event("ignored", Some("old"), "system", json!([]));
    artifact["subtype"] = json!("generated_ui_state");
    write_events(
        &main,
        &[
            event("old", None, "user", json!([{"text":"Discarded draft"}])),
            user.clone(),
            thinking,
            calling,
            result,
            artifact,
        ],
    );
    write_events(&project.join("subagents/demo/agent-helper.jsonl"), &[user]);
    fs::write(project.join("chats/demo.runtime.json"), "{}").unwrap();
    fs::write(project.join("chats/demo.jsonl.stream"), "{}").unwrap();

    let store = TrajectoryStore::new_with_path(&root.join("trajectories.db")).unwrap();
    let config = CollectorConfig {
        scan_interval_secs: 1,
        scan_dirs: Some(vec![projects]),
        maintenance: TrajectoryMaintenancePolicy::default(),
    };
    scan_once(&store, &config);

    let record = store
        .get("demo")
        .unwrap()
        .expect("Qwen Code session should be collected");
    assert_eq!(record.source, "qwen-code");
    assert_eq!(record.project, "docs+demo");
    assert_eq!(
        record.first_user_message.as_deref(),
        Some("Inspect this branch")
    );
    assert_eq!(record.model_name.as_deref(), Some("qwen-fixture"));
    assert_eq!(record.total_prompt_tokens, Some(60));
    assert_eq!(record.total_completion_tokens, Some(5));
    assert_eq!(record.num_steps, 2);
    let trajectory: Value = serde_json::from_str(&record.atif_json).unwrap();
    assert!(!record.atif_json.contains("Discarded draft"));
    assert!(record.atif_json.contains("check files"));
    assert!(record.atif_json.contains("I will inspect it"));
    let agent = &trajectory["steps"][1];
    assert_eq!(agent["metrics"]["cached_tokens"], 20);
    assert_eq!(agent["tool_calls"][0]["tool_call_id"], "read-1");
    let observation = &agent["observation"]["results"][0];
    assert_eq!(observation["source_call_id"], "read-1");
    assert_eq!(observation["extra"]["is_error"], true);
    assert!(
        store
            .get("demo:subagent:agent-helper")
            .unwrap()
            .unwrap()
            .is_subagent
    );
    assert_eq!(store.count().unwrap(), 2);

    let before = fs::read_to_string(&main).unwrap();
    let safe_prefix = before.strip_suffix("{\"uuid\":").unwrap();
    let mut rewind = event("rewind", None, "system", json!([]));
    rewind["subtype"] = json!("rewind");
    fs::write(&main, format!("{safe_prefix}{rewind}\n")).unwrap();
    scan_once(&store, &config);
    assert!(store.get("demo").unwrap().is_none());
    assert_eq!(store.count().unwrap(), 1);
    drop(store);
    fs::remove_dir_all(&root).unwrap();
}

#[test]
fn usage_only_round_counts_once_with_a_separately_recorded_tool_call() {
    let user = event("u", None, "user", json!([{"text":"Check the notes"}]));
    let mut round = event("a", Some("u"), "assistant", json!([]));
    round["model"] = json!("qwen-round");
    round["usageMetadata"] = json!({
        "promptTokenCount":40,"cachedContentTokenCount":10,
        "candidatesTokenCount":2,"thoughtsTokenCount":3
    });
    let call = event(
        "c",
        Some("a"),
        "assistant",
        json!([{"functionCall":{"id":"read-2","name":"read_file","args":{}}}]),
    );
    let result = event(
        "r",
        Some("c"),
        "tool_result",
        json!([{"functionResponse":{"id":"read-2","name":"read_file","response":{"output":"ok"}}}]),
    );
    let mut empty = event("e", Some("r"), "assistant", json!([]));
    empty["usageMetadata"] = json!({"promptTokenCount":"unknown"});
    let events = [user, round, call, result, empty];
    let trajectory =
        agentsight_trajectory_collector::qwen::convert_qwen_events(&events, "demo").unwrap();
    let doc = trajectory.to_json_value().unwrap();
    assert_eq!(trajectory.steps.len(), 2);
    assert_eq!(doc["final_metrics"]["total_prompt_tokens"], 40);
    assert_eq!(doc["final_metrics"]["total_completion_tokens"], 5);
    assert_eq!(doc["agent"]["model_name"], "qwen-round");
    let step = &doc["steps"][1];
    assert_eq!(step["metrics"]["cached_tokens"], 10);
    assert_eq!(
        step["observation"]["results"][0]["source_call_id"],
        "read-2"
    );
}

#[test]
fn preview_uses_the_display_prompt_without_rewriting_literal_examples() {
    let tag =
        "<qwen:user-prompt-submit-context>\nworkspace hints\n</qwen:user-prompt-submit-context>";
    let convert = |parts: Value, payload: Value| {
        let mut user = event("u", None, "user", parts);
        user["systemPayload"] = payload;
        let events = [user];
        let doc = agentsight_trajectory_collector::qwen::convert_qwen_events(&events, "demo")
            .unwrap()
            .to_json_value()
            .unwrap();
        doc["steps"][0]["message"].clone()
    };
    let parts = json!([{"text":"expanded"}, {"text":tag}]);
    let visible = json!({"displayText":"Inspect @notes"});
    assert_eq!(convert(parts.clone(), visible.clone()), "Inspect @notes");
    assert_eq!(convert(parts, Value::Null), "expanded");
    let literal = json!([{"text":tag}]);
    assert_eq!(convert(literal.clone(), visible), tag);
    assert_eq!(
        convert(literal, json!({"displayText":"","hookContext":"hints"})),
        ""
    );
}
