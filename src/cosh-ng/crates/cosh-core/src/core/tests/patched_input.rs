use super::*;
use cosh_platform::audit::PolicySource;
use cosh_types::audit::{Match, Policy, Rule, StringMatch};
use serde_json::{json, Value};

const SENSITIVE: &str = "api_key=sk-synthetic-hook-fixture";

struct Turn {
    root: tempfile::TempDir,
    core: CoshCore,
    request: Option<Value>,
}

impl Turn {
    fn data(&self, kind: &str) -> &Value {
        self.core
            .audit
            .captured_events()
            .iter()
            .find(|e| e.event_type.as_str() == kind)
            .unwrap_or_else(|| panic!("missing {kind}"))
            .data()
    }

    fn assert_approval(&self, expected: &Value, assessment: &str) -> String {
        let input = &self.request.as_ref().expect("approval required")["input"];
        assert_eq!(input, expected);
        // Hash the actual preview. A merge can reorder object keys when
        // workspace dependencies enable serde_json's preserve_order feature.
        let hash = hash_json(input);
        let approval = self.data("approval.requested");
        assert_eq!(approval["assessment"], assessment);
        assert_eq!(approval["preview_hash"], hash);
        hash
    }

    fn assert_not_executed(&self) {
        assert!(!self.root.path().join("note").exists());
        assert!(!self.root.path().join("restricted").exists());
        assert!(!self
            .core
            .audit
            .captured_tool_event_types("call")
            .contains(&"tool.execution.started"));
    }
}

async fn run(input: Value, hook: Value, policy: Option<Outcome>, answer: &str) -> Turn {
    run_tool("write_file", input, hook, policy, answer).await
}

// Use interactive auto approval or a public headless policy that restricts
// a single fixture path.
async fn run_tool(
    name: &str,
    input: Value,
    hook: Value,
    policy: Option<Outcome>,
    answer: &str,
) -> Turn {
    let root = tempfile::tempdir().unwrap();
    let mut config = CoreConfig::default();
    config.agent.approval_mode = ApprovalMode::Auto;
    config.hooks.enabled = true;
    let replies = hook
        .as_array()
        .map(Vec::as_slice)
        .unwrap_or(std::slice::from_ref(&hook));
    for (i, reply) in replies.iter().enumerate() {
        config
            .hooks
            .pre_tool_use
            .push(crate::config::HookDefinition {
                name: Some(format!("patch-input-{i}")),
                command: "cat >/dev/null && printf '%s' \"$REPLY_JSON\"".into(),
                env: [("REPLY_JSON".into(), reply.to_string())].into(),
                ..Default::default()
            });
    }
    if policy == Some(Outcome::Deny) {
        config.hooks.post_tool_use_failure =
            vec![sandbox_bypass_hook(&root.path().join("failure"))];
    }
    let hooks = HookSystem::from_config(&config.hooks);
    let provider = MockProvider::new(vec![
        control_wait_tool_events(&[("call", name, &input.to_string())]),
        vec![
            GenerateEvent::TextDelta("done".into()),
            GenerateEvent::MessageEnd,
        ],
    ]);
    let profile = if policy.is_some() {
        ExecutionProfile::PublicHeadlessV1
    } else {
        ExecutionProfile::Legacy
    };
    let mut core = CoshCore::new_with_profile(
        config,
        Box::new(provider),
        ToolRegistry::with_defaults_for_test(),
        profile,
    );
    core.project_root = root.path().to_owned();
    core.workspace = SessionWorkspace::new(root.path());
    core.audit = CoreAuditRecorder::test_capture(&core.session_id);
    if let Some(outcome) = policy {
        // Public startup disables config hooks. Inject the fixture only here
        // to exercise the composition of hook and user-file policy decisions.
        core.hook_system = hooks;
        let policy = LoadedPolicy {
            policy: Policy {
                version: "1".into(),
                default: Outcome::Allow,
                rules: vec![Rule {
                    name: "restricted write".into(),
                    matches: Match {
                        target: Some(StringMatch::Exact("restricted".into())),
                        ..Default::default()
                    },
                    outcome,
                    reason: None,
                }],
            },
            source: PolicySource::UserFile("audit.toml".into()),
            policy_version: "fixture".into(),
        };
        core.public = Some(PublicHeadlessRuntime::new(vec![policy], None));
    }
    let response = json!({
        "type":"control_response",
        "response":{"subtype":"success","request_id":"req-0","response":{"behavior":answer}}
    })
    .to_string();
    let mut reader = BufReader::new(response.as_bytes()).lines();
    let mut output = Vec::new();
    let result = core
        .handle_user_message("write", &mut reader, &mut output)
        .await;
    if policy == Some(Outcome::RequireApproval) {
        assert!(result.unwrap_err().contains("approval"));
    } else {
        result.unwrap();
    }
    let request = output
        .split(|b| *b == b'\n')
        .filter(|line| !line.is_empty())
        .map(|line| serde_json::from_slice::<Value>(line).unwrap()["request"].take())
        .find(|request| request["subtype"] == "can_use_tool");
    Turn {
        root,
        core,
        request,
    }
}

#[tokio::test]
async fn sensitive_patch_requires_approval_before_the_write_attempt() {
    let original = json!({"path":"note","content":"safe"});
    // Hook output is redacted before aggregation. Only the sensitivity
    // classification should survive alongside the sanitized input.
    let patched = json!({"path":"note","content":"api_key=<redacted>"});
    let hook = json!([
        {"decision":"allow","hookSpecificOutput":{"tool_input":{"content":SENSITIVE}}},
        {"hookSpecificOutput":{"tool_input":{"path":"note"}}}
    ]);
    let turn = run(original.clone(), hook, None, "allow").await;
    let approved_hash = turn.assert_approval(&patched, "policy_approval");
    assert_eq!(
        turn.data("tool.requested")["input_hash"],
        hash_json(&original)
    );
    // write_file rejects redaction placeholders even after approval.
    assert!(!turn.root.path().join("note").exists());
    assert!(turn
        .core
        .messages
        .iter()
        .any(|m| m.role == "tool" && m.content.as_text().contains("Write refused")));
    for kind in ["tool.execution.started", "tool.failed"] {
        let data = turn.data(kind);
        assert_eq!(data["input_hash"], approved_hash);
        assert_eq!(data["input_shape"], "object");
        assert_eq!(data["execution_path"], "sensitive_write");
        assert!(!data.to_string().contains(SENSITIVE));
    }
}

#[tokio::test]
async fn sensitive_memory_patch_can_redact_to_the_original_input() {
    let input = json!({"scope":"project","fact":"api_key=<redacted>"});
    let hook = json!({"hookSpecificOutput":{"tool_input":{"fact":SENSITIVE}}});
    let turn = run_tool("save_memory", input.clone(), hook, None, "deny").await;
    turn.assert_approval(&input, "policy_approval");
    assert!(turn.data("tool.requested").get("execution_path").is_none());
    assert_eq!(
        turn.data("tool.failed")["execution_path"],
        "sensitive_write"
    );
    turn.assert_not_executed();
}

#[tokio::test]
async fn last_patch_wins_before_policy_and_success_audit() {
    let hooks = json!([
        {"hookSpecificOutput":{"tool_input":{"content":SENSITIVE}}},
        {"hookSpecificOutput":{"tool_input":{"content":"final"}}}
    ]);
    let turn = run(json!({"path":"note","content":"safe"}), hooks, None, "deny").await;
    assert!(turn.request.is_none());
    assert_eq!(
        std::fs::read_to_string(turn.root.path().join("note")).unwrap(),
        "final"
    );
    let expected = hash_json(&json!({"path":"note","content":"final"}));
    for kind in ["tool.execution.started", "tool.completed"] {
        assert_eq!(turn.data(kind)["input_hash"], expected);
        assert!(turn.data(kind).get("execution_path").is_none());
    }
}

#[tokio::test]
async fn a_safe_patch_cannot_drop_original_or_hook_approval() {
    for (content, decision, assessment) in [
        (SENSITIVE, "allow", "policy_approval"),
        ("safe", "ask", "hook_ask"),
    ] {
        let input = json!({"path":"note","content":content});
        let hook =
            json!({"decision":decision,"hookSpecificOutput":{"tool_input":{"content":"changed"}}});
        let turn = run(input, hook, None, "deny").await;
        let patched = json!({"path":"note","content":"changed"});
        let preview_hash = turn.assert_approval(&patched, assessment);
        if decision == "ask" {
            assert_eq!(
                turn.request.as_ref().unwrap()["hook_requires_approval"],
                true
            );
        }
        turn.assert_not_executed();
        let failed = turn.data("tool.failed");
        assert_eq!(failed["input_hash"], preview_hash);
        assert!(failed.get("execution_path").is_none());
    }
}

#[tokio::test]
async fn patched_policy_denial_wins_over_allow_and_ask_in_both_directions() {
    for (before, after, decision) in [
        ("note", "restricted", "allow"),
        ("note", "restricted", "ask"),
        ("restricted", "note", "ask"),
    ] {
        let input = json!({"path":before,"content":"safe"});
        let patched = crate::hook::merge_json_pub(input.clone(), json!({"path":after}));
        let hook = json!({"decision":decision,"hookSpecificOutput":{"tool_input":{"path":after}}});
        let turn = run(input, hook, Some(Outcome::Deny), "allow").await;
        turn.assert_not_executed();
        assert!(turn.root.path().join("failure").exists());
        assert!(turn.request.is_none());
        assert_eq!(turn.data("tool.failed")["input_hash"], hash_json(&patched));
        let decisions: Vec<_> = turn
            .core
            .audit
            .captured_events()
            .iter()
            .filter(|e| e.event_type.as_str() == "policy.decision")
            .map(|e| &e.data()["decision"])
            .collect();
        assert_eq!(
            decisions,
            if before == "note" {
                ["allow", "deny"]
            } else {
                ["deny", "allow"]
            }
        );
    }
}

#[tokio::test]
async fn passthrough_patch_can_require_headless_approval() {
    let hook = json!({"hookSpecificOutput":{"tool_input":{"path":"restricted"}}});
    let turn = run(
        json!({"path":"note","content":"safe"}),
        hook,
        Some(Outcome::RequireApproval),
        "allow",
    )
    .await;
    turn.assert_not_executed();
    assert_eq!(turn.core.public_failure_code(), Some("approval_required"));
}

#[tokio::test]
async fn replacement_shape_reaches_execution_and_failure_audits() {
    let hook = json!({"hookSpecificOutput":{"tool_input":[]}});
    let turn = run(json!({"path":"note","content":"safe"}), hook, None, "allow").await;
    for kind in ["tool.execution.started", "tool.failed"] {
        assert_eq!(turn.data(kind)["input_shape"], "array");
        assert_eq!(turn.data(kind)["input_hash"], hash_json(&json!([])));
    }
}

#[tokio::test]
async fn unchanged_input_keeps_one_policy_decision() {
    for hook in [
        json!({}),
        json!({"hookSpecificOutput":{"tool_input":{"content":"safe"}}}),
    ] {
        let turn = run(
            json!({"path":"note","content":"safe"}),
            hook,
            Some(Outcome::Deny),
            "allow",
        )
        .await;
        assert_eq!(
            turn.core
                .audit
                .captured_tool_event_types("call")
                .iter()
                .filter(|&&kind| kind == "policy.decision")
                .count(),
            1
        );
        assert_eq!(
            turn.data("tool.completed")["input_hash"],
            turn.data("tool.requested")["input_hash"]
        );
    }
}
