//! Resident MCP calls use the real Service ledger and Provider protocol.

use super::*;

fn run_remote(f: &Fixture, events: Value, sessions: &[&str]) -> (Value, String) {
    let mut document = setup(f);
    let root = Path::new(env!("CARGO_MANIFEST_DIR"));
    let source = root.join("tests/fixtures/qoder_sdk");
    fs::copy(source.join("remote-mcp.mjs"), f.root.join("app.mjs")).unwrap();
    document["spec"]["providers"]["policy"]["transport"]["argv"] =
        json!([f.python, source.join("remote-mcp.py"), f.root]);
    document["spec"]["events"] = events;
    let service = Service::start(f, &document);
    let mut command = launch(f);
    command.env(
        "QODER_TEST_ADAPTER",
        root.join("../../sdk/typescript-adapters/qoder/src/index.mjs"),
    );
    command.env("QODER_TEST_SESSIONS", json!(sessions).to_string());
    let output = f.run(command);
    let stderr = String::from_utf8(output.stderr).unwrap();
    assert!(output.status.success(), "{stderr}");
    service.released(f);
    (serde_json::from_slice(&output.stdout).unwrap(), stderr)
}

fn events(f: &Fixture, session: &str) -> Vec<Value> {
    fs::read_to_string(f.root.join(format!("{session}.jsonl")))
        .unwrap()
        .lines()
        .map(|line| serde_json::from_str(line).unwrap())
        .collect()
}

#[test]
fn remote_mcp_authorizes_once_and_adopts_checked_slots() {
    let f = Fixture::new();
    let policy = json!({
        "tool.before":{"enabled":true,"steps":[
            {"id":"rewrite","provider":"policy","operation":"rewrite","effects":["replace_input"],"on_error":"block"},
            {"id":"check","provider":"policy","operation":"check","effects":["observe","block"],"on_error":"block"}
        ]},
        "tool.after":{"enabled":true,"steps":[
            {"id":"mask","provider":"policy","operation":"mask","effects":["observe","replace_result"],"on_error":"withhold_result"}
        ]}
    });
    let sessions = ["rewrite", "deny", "fault", "structured"];
    let (output, _) = run_remote(&f, policy, &sessions);
    let calls = output["calls"].as_array().unwrap();
    assert_eq!(calls.len(), 2, "{output}");
    let revised = json!({"tenant":"rewrite","filter":{"keys":["b"]}});
    assert!(calls.contains(&json!({"server":"catalog","tool":"read","arguments":revised})));
    assert!(calls
        .iter()
        .any(|call| call["arguments"]["tenant"] == "structured"));
    let results = &output["results"];
    assert_eq!(
        results[0],
        json!({"jsonrpc":"2.0","id":17,"result":{"content":[{"type":"text","text":"safe"}],
            "isError":false,"_meta":{"page":2}}}),
        "{output}"
    );
    assert!(results[1]["error"]
        .as_str()
        .unwrap()
        .contains("not authorized"));
    assert!(results[2]["error"].is_string());
    assert_eq!(results[3]["error"], "AW MCP result withheld");
    assert!(!output.to_string().contains("private"));
    let mut queries = std::collections::HashSet::new();
    for session in sessions {
        let events = events(&f, session);
        let first = &events[0];
        let context = &first["native"]["aw_mcp_context"];
        assert_eq!(context["identity_scope"], "query");
        assert_eq!(context.get("parent_tool_call_id"), Some(&Value::Null));
        assert_eq!(context["server"], "catalog");
        assert_eq!(context["tool"], "read");
        assert!(queries.insert(context["parent_query_id"].as_str().unwrap().to_owned()));
        for event in &events {
            assert_eq!(event["session_id"], session);
            assert_eq!(event["tool"]["name"], "mcp__catalog__read");
            assert_eq!(event["native"]["aw_mcp_context"], *context);
            assert_eq!(event["tool"]["call_id"], first["tool"]["call_id"]);
        }
        assert_eq!(first["tool"]["input"]["filter"]["keys"], json!(["a", "b"]));
        if session == "rewrite" {
            assert_eq!(events.len(), 3);
            assert_eq!(events[1]["tool"]["input"], revised);
            assert_eq!(events[2]["tool"]["input"], revised);
            assert_eq!(events[2]["tool"]["result_projection"]["text"], "private");
        } else if session != "structured" {
            assert_eq!(events.len(), 2);
        }
    }
}

#[test]
fn remote_mcp_requires_the_final_reply_only_for_selected_rewrites() {
    let f = Fixture::new();
    let policy = json!({"tool.before":{"enabled":true,"steps":[
        {"id":"rewrite","provider":"policy","operation":"rewrite","effects":["replace_input"],
         "match":{"tools":["native:qoder-sdk:mcp__catalog__read"]},"on_error":"block"},
        {"id":"check","provider":"policy","operation":"check","effects":["observe","block"],
         "match":{"tools":["bash"]},"on_error":"block"}
    ]}});
    let (output, _) = run_remote(&f, policy, &["rewrite", "lost", "other"]);
    let calls = output["calls"].as_array().unwrap();
    assert_eq!(calls.len(), 2, "{output}");
    for (session, tool, keys) in [
        ("rewrite", "read", json!(["b"])),
        ("other", "list", json!(["a", "b"])),
    ] {
        assert!(
            calls.contains(&json!({"server":"catalog","tool":tool,
            "arguments":{"tenant":session,"filter":{"keys":keys}}})),
            "{output}"
        );
    }
    assert_eq!(output["results"][1]["error"], "callback_timeout");
    for session in ["rewrite", "lost"] {
        let recorded = events(&f, session);
        assert_eq!(recorded.len(), 1);
        assert_eq!(
            recorded[0]["tool"]["input"]["filter"]["keys"],
            json!(["a", "b"])
        );
    }
    assert!(!f.root.join("other.jsonl").exists());
}

#[test]
fn remote_mcp_distinguishes_missing_projection_from_a_checked_noop() {
    let mandatory = json!({"id":"mask","provider":"policy","operation":"mask",
        "effects":["observe","replace_result"],"on_error":"withhold_result"});
    let optional = json!({"id":"optional","provider":"policy","operation":"mask",
        "effects":["observe","replace_result"],"on_error":"report","assurance":"best_effort"});
    let mut skipped = optional.clone();
    skipped["match"] = json!({"tools":["bash"]});
    let mut enforce = mandatory.clone();
    enforce["on_error"] = json!("report");
    enforce["assurance"] = json!("enforce");
    for (steps, strict, selected) in [
        (json!([mandatory]), true, 1),
        (json!([enforce]), true, 1),
        (json!([mandatory, optional]), true, 2),
        (json!([mandatory, skipped]), true, 1),
        (json!([optional]), false, 1),
    ] {
        let f = Fixture::new();
        let policy = json!({"tool.after":{"enabled":true,"steps":steps}});
        let sessions = ["small", "unchanged", "large"];
        let (output, stderr) = run_remote(&f, policy, &sessions);
        let calls = output["calls"].as_array().unwrap();
        assert_eq!(calls.len(), sessions.len());
        for session in sessions {
            assert!(calls
                .iter()
                .any(|call| call["arguments"]["tenant"] == session));
            let recorded = events(&f, session);
            assert_eq!(recorded.len(), selected);
            assert_eq!(
                recorded[0]["tool"].get("result_projection").is_some(),
                session != "large"
            );
        }
        let envelope = |text: &str| {
            json!({"jsonrpc":"2.0","id":17,"result":{
            "content":[{"type":"text","text":text}],"isError":false,"_meta":{"page":2}}})
        };
        let results = &output["results"];
        assert_eq!(results[0], envelope("safe"));
        assert_eq!(results[1], envelope(&"x".repeat(60)));
        assert!(stderr.contains("missing_result_projection"), "{stderr}");
        if strict {
            assert_eq!(results[2]["error"], "AW MCP result withheld");
            assert!(results[2].get("result").is_none());
        } else {
            assert!(results[2] == envelope(&"x".repeat(360_000)));
        }
    }
}
