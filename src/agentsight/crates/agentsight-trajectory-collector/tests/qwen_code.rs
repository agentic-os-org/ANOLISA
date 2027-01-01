use std::fs;
use std::path::PathBuf;

use agentsight_trajectory_collector::{
    qwen::convert_qwen_events, scan_once, CollectorConfig, TrajectoryStore,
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

fn fixture(label: &str) -> (PathBuf, TrajectoryStore, CollectorConfig) {
    let root = std::env::temp_dir().join(format!("qwen-{label}-{}", std::process::id()));
    fs::create_dir(&root).unwrap();
    let projects = root.join(".qwen/projects");
    fs::create_dir_all(projects.join("work/chats")).unwrap();
    let store = TrajectoryStore::new_with_path(&root.join("trajectories.db")).unwrap();
    let config = CollectorConfig {
        scan_interval_secs: 1,
        scan_dirs: Some(vec![projects]),
        maintenance: Default::default(),
    };
    (root, store, config)
}

fn preview(events: &[Value]) -> Value {
    let trajectory = convert_qwen_events(events, "demo").unwrap();
    trajectory.to_json_value().unwrap()
}

#[test]
fn collects_only_active_qwen_branch_and_discovered_subagents() {
    let (root, store, config) = fixture("code");
    let project = root.join(".qwen/projects/work");
    let main = project.join("chats/demo.jsonl");
    let request = "Inspect this branch";
    let user = event("u", None, "user", json!([{"text":request}]));
    let thought = json!([{"text":"check files","thought":true}]);
    let mut thinking = event("a", Some("u"), "assistant", thought);
    thinking["model"] = json!("qwen-fixture");
    thinking["usageMetadata"] = json!({"promptTokenCount":30,"candidatesTokenCount":1});
    let call = json!({"id":"read-1","name":"read_file","args":{"file_path":"notes.md"}});
    let parts = json!([{"text":"I will inspect it"}, {"functionCall":call}]);
    let mut calling = event("a", Some("u"), "assistant", parts);
    calling["usageMetadata"] = json!({
        "promptTokenCount":60,"cachedContentTokenCount":20,
        "candidatesTokenCount":3,"thoughtsTokenCount":2
    });
    let response = json!({"name":"read_file","response":{"output":"missing notes"}});
    let parts = json!([{"functionResponse":response},{"text":"tool output notice"}]);
    let result = event("r", Some("a"), "tool_result", parts);
    let mut metadata = event("r", Some("a"), "tool_result", json!([]));
    metadata["toolCallResult"] = json!({"callId":"read-1","status":"error"});
    let mut artifact = event("ignored", Some("old"), "system", json!([]));
    artifact["subtype"] = json!("generated_ui_state");
    let old = event("old", None, "user", json!([{"text":"Discarded draft"}]));
    let data = format!("{old}\n{user}\n{thinking}\n{calling}\n{result}\n{metadata}\n{artifact}\n");
    let partial = "{\"uuid\":";
    fs::write(&main, format!("{data}{partial}")).unwrap();
    let subs = project.join("subagents/demo");
    fs::create_dir_all(&subs).unwrap();
    let helper = subs.join("agent-helper.jsonl");
    fs::write(helper, format!("{user}\n{partial}")).unwrap();
    fs::write(project.join("chats/demo.runtime.json"), "{}").unwrap();
    fs::write(project.join("chats/demo.jsonl.stream"), "{}").unwrap();

    scan_once(&store, &config);

    let record = store.get("demo").unwrap().expect("Qwen Code session");
    assert_eq!(record.source, "qwen-code");
    assert_eq!(record.project, "docs+demo");
    assert_eq!(record.first_user_message.as_deref(), Some(request));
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
    let sub = store.get("demo:subagent:agent-helper").unwrap().unwrap();
    assert!(sub.is_subagent);
    assert_eq!(store.count().unwrap(), 2);

    let readback = fs::read_to_string(&main).unwrap();
    assert_eq!(readback, format!("{data}{partial}"));
    let mut rewind = event("rewind", None, "system", json!([]));
    rewind["subtype"] = json!("rewind");
    fs::write(&main, format!("{data}{rewind}\n")).unwrap();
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
    let call = json!([{"functionCall":{"id":"read-2","name":"read_file","args":{}}}]);
    let call = event("c", Some("a"), "assistant", call);
    let read = json!({"id":"read-2","name":"read_file","response":{"output":"ok"}});
    let parts = json!([{"functionResponse":read}]);
    let result = event("r", Some("c"), "tool_result", parts);
    let mut empty = event("e", Some("r"), "assistant", json!([]));
    empty["usageMetadata"] = json!({"promptTokenCount":"unknown"});
    let doc = preview(&[user, round, call, result, empty]);
    assert_eq!(doc["steps"].as_array().unwrap().len(), 2);
    assert_eq!(doc["final_metrics"]["total_prompt_tokens"], 40);
    assert_eq!(doc["final_metrics"]["total_completion_tokens"], 5);
    assert_eq!(doc["agent"]["model_name"], "qwen-round");
    let step = &doc["steps"][1];
    assert_eq!(step["metrics"]["cached_tokens"], 10);
    let result = &step["observation"]["results"][0];
    assert_eq!(result["source_call_id"], "read-2");
}

#[test]
fn preview_uses_the_display_prompt_without_rewriting_literal_examples() {
    let tag =
        "<qwen:user-prompt-submit-context>\nworkspace hints\n</qwen:user-prompt-submit-context>";
    let convert = |parts: Value, payload: Value| {
        let mut user = event("u", None, "user", parts);
        user["systemPayload"] = payload;
        preview(&[user])["steps"][0]["message"].clone()
    };
    let parts = json!([{"text":"expanded"}, {"text":tag}]);
    let visible = json!({"displayText":"Inspect @notes"});
    assert_eq!(convert(parts.clone(), visible.clone()), "Inspect @notes");
    assert_eq!(convert(parts, Value::Null), "expanded");
    let literal = json!([{"text":tag}]);
    assert_eq!(convert(literal.clone(), visible), tag);
    let empty = json!({"displayText":"","hookContext":"hints"});
    assert_eq!(convert(literal, empty), "");
}

#[test]
fn mixed_sessions_cannot_replace_the_last_good_snapshot() {
    let (root, store, config) = fixture("mixed");
    let main = root.join(".qwen/projects/work/chats/demo.jsonl");
    let request = "Original request";
    let original = event("u", None, "user", json!([{"text":request}]));
    let mut other = event("v", None, "user", json!([{"text":"Unrelated request"}]));
    other["sessionId"] = json!("another-session");
    fs::write(&main, format!("{original}\n")).unwrap();
    scan_once(&store, &config);
    let saved = store.get("demo").unwrap().unwrap();

    fs::write(&main, format!("{original}\n{other}\n")).unwrap();
    scan_once(&store, &config);
    let retained = store.get("demo").unwrap().unwrap();
    assert_eq!(retained.first_user_message.as_deref(), Some(request));
    assert_eq!(retained.atif_json, saved.atif_json);
    assert_eq!(retained.file_size, saved.file_size);

    let answer = event("a", Some("u"), "assistant", json!([{"text":"Done"}]));
    fs::write(&main, format!("{original}\n{answer}\n")).unwrap();
    scan_once(&store, &config);
    assert_eq!(store.get("demo").unwrap().unwrap().num_steps, 2);
    drop(store);
    fs::remove_dir_all(&root).unwrap();
}

#[test]
fn side_records_cannot_anchor_a_conversation_fragment() {
    let mut side = event("u", None, "system", json!([]));
    side["subtype"] = json!("session_sources_snapshot");
    let prompt = event("u", None, "user", json!([{"text":"Visible request"}]));
    let doc = preview(&[side, prompt]);
    assert_eq!(doc["steps"][0]["message"], "Visible request");
}

#[test]
fn batched_replies_use_their_own_call_and_status() {
    let user = event("u", None, "user", json!([{"text":"Check files"}]));
    // A later explicit ID disambiguates even two calls to the same tool.
    for tool in ["list_directory", "read_file"] {
        let parts = json!([
            {"functionCall":{"id":"ok","name":tool,"args":{}}},
            {"functionCall":{"id":"read","name":"read_file","args":{}}}
        ]);
        let calls = event("a", Some("u"), "assistant", parts);
        let parts = json!([
            {"functionResponse":{"name":tool,"response":{"output":"notes.md"}}},
            {"functionResponse":{"id":"read","name":"read_file","response":{"output":"missing"}}}
        ]);
        let mut reply = event("r", Some("a"), "tool_result", parts);
        reply["toolCallResult"] = json!({"callId":"read","status":"error"});
        let doc = preview(&[user.clone(), calls, reply]);
        let results = &doc["steps"][1]["observation"]["results"];
        assert_eq!(results[0]["source_call_id"], "ok", "{results}");
        assert_eq!(results[0]["extra"]["is_error"], false);
        assert_eq!(results[1]["source_call_id"], "read");
        assert_eq!(results[1]["extra"]["is_error"], true);
    }
}
