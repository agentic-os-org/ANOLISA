use super::*;
use cosh_types::audit::KnownAuditEventType;

#[tokio::test]
async fn required_audit_failure_keeps_the_public_provider_error_code() {
    let mut tools = ToolRegistry::new();
    tools.register(Box::new(crate::tool::read_file::ReadFileTool::new()));
    let provider = MockProvider::new(vec![control_wait_tool_events(&[
        ("current", "read_file", r#"{"path":"unread"}"#),
        ("later", "read_file", r#"{"path":"also-unread"}"#),
    ])]);
    let mut core = CoshCore::new_with_profile(
        CoreConfig::default(),
        Box::new(provider),
        tools,
        crate::cli::ExecutionProfile::PublicHeadlessV1,
    );
    core.audit = CoreAuditRecorder::test_capture_except(
        &core.session_id,
        KnownAuditEventType::ToolExecutionStarted,
    );
    let mut reader = empty_reader().await;
    let mut output = Vec::new();

    let error = core
        .handle_user_message("read both files", &mut reader, &mut output)
        .await
        .unwrap_err();

    assert!(error.contains("AUDIT_REQUIRED_UNAVAILABLE"), "{error}");
    assert_eq!(core.public_failure_code(), Some("provider_error"));
    let results = core
        .messages
        .iter()
        .filter(|message| message.role == "tool")
        .collect::<Vec<_>>();
    assert_eq!(results.len(), 2);
    assert_eq!(results[0].tool_call_id.as_deref(), Some("current"));
    assert!(results[0].content.as_text().contains("audit"));
    assert_eq!(results[1].tool_call_id.as_deref(), Some("later"));
    assert!(results[1].content.as_text().contains("earlier tool call"));
}

struct FailingShellTool {
    calls: Arc<AtomicUsize>,
}

#[async_trait]
impl Tool for FailingShellTool {
    fn name(&self) -> &str {
        "shell"
    }

    fn description(&self) -> &str {
        "A harmless operation that fails after execution"
    }

    fn parameters_schema(&self) -> serde_json::Value {
        serde_json::json!({"type": "object"})
    }

    fn kind(&self) -> ToolKind {
        ToolKind::ShellExec
    }

    async fn invoke(
        &self,
        _params: serde_json::Value,
        _context: &ToolContext,
    ) -> Result<ToolResult, String> {
        self.calls.fetch_add(1, Ordering::SeqCst);
        Ok(ToolResult::error("operation failed after running"))
    }
}

#[tokio::test]
async fn audit_failure_before_bypass_preserves_the_executed_result() {
    for (failing, successful_matches) in [
        (KnownAuditEventType::ApprovalResolved, 0),
        (KnownAuditEventType::ToolExecutionStarted, 1),
    ] {
        let temporary = tempfile::tempdir().unwrap();
        let marker = temporary.path().join("hook-ran");
        let calls = Arc::new(AtomicUsize::new(0));
        let mut config = CoreConfig::default();
        config.agent.approval_mode = ApprovalMode::Trust;
        config.hooks.enabled = true;
        config.hooks.post_tool_use_failure = vec![sandbox_bypass_hook(&marker)];
        let provider = MockProvider::new(vec![
            control_wait_tool_events(&[
                ("current", "shell", r#"{"command":"echo harmless"}"#),
                ("later", "shell", r#"{"command":"echo later"}"#),
            ]),
            vec![
                GenerateEvent::TextDelta("Provider continued.".to_string()),
                GenerateEvent::MessageEnd,
            ],
        ]);
        let mut tools = ToolRegistry::new();
        tools.register(Box::new(FailingShellTool {
            calls: Arc::clone(&calls),
        }));
        let mut core = CoshCore::new_legacy(config, Box::new(provider), tools);
        core.audit = CoreAuditRecorder::test_capture_except_after(
            &core.session_id,
            failing,
            successful_matches,
        );
        let input = concat!(
            r#"{"type":"control_response","response":{"subtype":"success","request_id":"req-0","response":{"behavior":"allow"}}}"#,
            "\n"
        );
        let mut reader = BufReader::new(input.as_bytes()).lines();
        let mut output = Vec::new();

        let error = core
            .handle_user_message("run the batch", &mut reader, &mut output)
            .await
            .unwrap_err();

        assert!(error.contains("AUDIT_REQUIRED_UNAVAILABLE"), "{error}");
        assert!(marker.exists(), "the bypass hook must have run");
        assert_eq!(calls.load(Ordering::SeqCst), 1);
        let results = core
            .messages
            .iter()
            .filter(|message| message.role == "tool")
            .collect::<Vec<_>>();
        assert_eq!(results.len(), 2);
        assert_eq!(results[0].tool_call_id.as_deref(), Some("current"));
        assert_eq!(
            results[0].content.as_text(),
            "operation failed after running"
        );
        assert_eq!(results[1].tool_call_id.as_deref(), Some("later"));
        assert!(results[1].content.as_text().contains("earlier tool call"));
        core.audit = CoreAuditRecorder::test_capture(&core.session_id);
        let recovered = core
            .handle_user_message("continue after recovery", &mut reader, &mut output)
            .await
            .unwrap();
        assert!(matches!(recovered, AgentTurnOutcome::Completed));
        assert_eq!(calls.load(Ordering::SeqCst), 1);
    }
}

#[tokio::test]
async fn required_audit_failure_pairs_the_current_and_remaining_calls() {
    for (scenario, tool, arguments, approval, failing) in [
        (
            "allowed execution",
            "shell",
            r#"{"command":"echo harmless"}"#,
            false,
            KnownAuditEventType::ToolExecutionStarted,
        ),
        (
            "approved execution",
            "shell",
            r#"{"command":"echo harmless"}"#,
            true,
            KnownAuditEventType::ToolExecutionStarted,
        ),
        (
            "approval resolution",
            "shell",
            r#"{"command":"echo harmless"}"#,
            true,
            KnownAuditEventType::ApprovalResolved,
        ),
        (
            "question execution",
            "ask_user_question",
            CONTROL_WAIT_QUESTION,
            false,
            KnownAuditEventType::ToolExecutionStarted,
        ),
        (
            "evidence execution",
            "cosh_shell_evidence",
            r#"{"action":"list_commands"}"#,
            false,
            KnownAuditEventType::ToolExecutionStarted,
        ),
    ] {
        let calls = Arc::new(AtomicUsize::new(0));
        let mut tools = ToolRegistry::new();
        tools.register(Box::new(CountingShellTool {
            calls: Arc::clone(&calls),
        }));
        let mut core = control_wait_core(
            control_wait_tool_events(&[
                ("current", tool, arguments),
                ("later", "shell", r#"{"command":"echo later"}"#),
            ]),
            tools,
        );
        if approval {
            core.config.agent.approval_mode = ApprovalMode::Recommend;
        }
        core.audit = CoreAuditRecorder::test_capture_except(&core.session_id, failing);
        let input = if approval {
            "{\"type\":\"control_response\",\"response\":{\"subtype\":\"success\",\"request_id\":\"req-0\",\"response\":{\"behavior\":\"allow\"}}}\n"
        } else {
            ""
        };
        let mut reader = BufReader::new(input.as_bytes()).lines();
        let mut output = Vec::new();

        let error = core
            .handle_user_message("run the batch", &mut reader, &mut output)
            .await
            .expect_err(scenario);

        assert!(
            error.contains("AUDIT_REQUIRED_UNAVAILABLE"),
            "{scenario}: {error}"
        );
        assert_eq!(calls.load(Ordering::SeqCst), 0, "{scenario}");
        let results = core
            .messages
            .iter()
            .filter(|message| message.role == "tool")
            .collect::<Vec<_>>();
        assert_eq!(results.len(), 2, "{scenario}: {:?}", core.messages);
        assert_eq!(
            results[0].tool_call_id.as_deref(),
            Some("current"),
            "{scenario}"
        );
        assert!(results[0].content.as_text().contains("audit"), "{scenario}");
        assert_eq!(
            results[1].tool_call_id.as_deref(),
            Some("later"),
            "{scenario}"
        );
        assert!(
            results[1].content.as_text().contains("earlier tool call"),
            "{scenario}"
        );

        core.audit = CoreAuditRecorder::test_capture(&core.session_id);
        let mut reader = empty_reader().await;
        let recovered = core
            .handle_user_message("continue after recovery", &mut reader, &mut output)
            .await
            .expect(scenario);
        assert!(
            matches!(recovered, AgentTurnOutcome::Completed),
            "{scenario}"
        );
        assert_eq!(calls.load(Ordering::SeqCst), 0, "{scenario}");
    }
}
