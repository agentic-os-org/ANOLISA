use super::approval_bridge::*;
use crate::runtime::evidence_delivery::record_readonly_compound_completion;
use crate::runtime::prelude::*;
use crate::tools::{ReadonlyPipelineError, ReadonlyPipelineOutput};

fn analysis_only_request() -> AgentRequest {
    AgentRequest {
        id: "agent-request-1".to_string(),
        session_id: "session-1".to_string(),
        command_block: CommandBlock {
            id: "cmd-1".to_string(),
            session_id: "session-1".to_string(),
            command: "ShellCommandCompleted evidence".to_string(),
            origin: Default::default(),
            cwd: "/tmp".to_string(),
            end_cwd: "/tmp".to_string(),
            started_at_ms: 0,
            ended_at_ms: 0,
            duration_ms: 0,
            exit_code: 0,
            status: CommandStatus::Completed,
            output: OutputRefs {
                terminal_output_ref: None,
                terminal_output_bytes: 0,
            },
            shell_environment_generation: None,
            audit_identity: None,
        },
        context_blocks: Vec::new(),
        context_hints: vec!["analysis-only continuation after foreground shell handoff".to_string()],
        user_input: Some("ShellCommandCompleted evidence".to_string()),
        findings: Vec::new(),
        mode: AgentMode::RecommendOnly,
        user_confirmed: true,
        hook_finding: None,
        recommended_skill: None,
    }
}

/// A plain provider run request (no analysis-continuation hints):
/// executor-route tests need the request's `command_block.cwd` to
/// reach the executor without tripping the analysis-only shell
/// denial policy.
fn compound_run_request() -> AgentRequest {
    let mut request = analysis_only_request();
    request.context_hints = Vec::new();
    request.user_input = Some("check disk usage".to_string());
    request
}

fn compound_tool_call_event(command: &str) -> GovernedEvent {
    GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: "run-1".to_string(),
            tool_id: None,
            name: "run_shell_command".to_string(),
            input: serde_json::json!({"command": command}).to_string(),
        },
        reason: "visible streamed tool call".to_string(),
        display_text: "visible streamed tool call".to_string(),
        auto_execute: false,
    }
}

#[test]
fn auto_mode_runs_fully_readonly_compound_through_executor() {
    let dir = tempfile::tempdir().expect("isolated execution cwd");
    std::fs::write(dir.path().join("cosh-fixture"), "fixture").expect("write fixture");
    let cwd = dir.path().display().to_string();
    for command in [
        "pwd && df -h",
        "find . -maxdepth 1 -name '*cosh*' 2>\"/dev/null\"",
    ] {
        // Both grants must execute and produce completion evidence without
        // queuing a shell handoff or leaving a pending approval card.
        let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
        let mut state = InlineState {
            approval_mode: CoshApprovalMode::Auto,
            ..InlineState::default()
        };
        let mut run_request = compound_run_request();
        run_request.command_block.cwd = cwd.clone();
        run_request.command_block.end_cwd = cwd.clone();
        let mut output = Vec::new();

        let handled = render_auto_approved_tool(
            &mut state,
            &[compound_tool_call_event(command)],
            Some(&run_request),
            AgentRunOrigin::Standard,
            &mut output,
            &adapter,
        )
        .expect("render auto approval");

        assert!(handled);
        assert!(state.control.shell_handoff().approved_is_empty());
        let evidence = state
            .evidence
            .latest_shell_command_completed()
            .expect("executor completion evidence");
        assert_eq!(evidence.command, command);
        assert_eq!(evidence.exit_code, 0, "readonly plan must really execute");
        assert_eq!(evidence.status, "completed");
        // R5: the executor runs in — and the evidence reports — the
        // requesting shell's directory, not this process's cwd.
        assert_eq!(evidence.cwd, cwd);
        assert_eq!(evidence.end_cwd, cwd);
        assert!(!evidence.provider_result_delivered);
        assert_eq!(
            evidence.provider_result_delivery_status,
            "not_provider_tool_request"
        );
        assert_eq!(state.approvals.requests.len(), 1);
        assert_eq!(
            state.approvals.requests[0].status,
            ApprovalRequestStatus::Approved
        );
    }
}

#[test]
fn audit_required_failure_blocks_compound_executor() {
    for command in ["pwd && df -h", "ls 2>/dev/null"] {
        // R5 P1 regression: when the required audit writer is
        // unavailable, record_auto_approved_request marks the request
        // Blocked; the executor route must honor that terminal state —
        // nothing executes and no completion evidence is recorded.
        let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
        let mut state = InlineState {
            approval_mode: CoshApprovalMode::Auto,
            audit: Some(
                crate::journal::audit::ShellAuditRecorder::test_required_unavailable("session-1"),
            ),
            ..InlineState::default()
        };
        let run_request = compound_run_request();
        let mut output = Vec::new();

        let handled = render_auto_approved_tool(
            &mut state,
            &[compound_tool_call_event(command)],
            Some(&run_request),
            AgentRunOrigin::Standard,
            &mut output,
            &adapter,
        )
        .expect("render auto approval");

        assert!(handled);
        assert!(
            state.evidence.latest_shell_command_completed().is_none(),
            "blocked request must never reach the executor"
        );
        assert_eq!(state.approvals.requests.len(), 1);
        assert_eq!(
            state.approvals.requests[0].status,
            ApprovalRequestStatus::Blocked
        );
        assert_eq!(
            state.approvals.requests[0].execution_path,
            Some("blocked_audit_required")
        );
    }
}

#[test]
fn compound_completion_status_mirrors_handoff_outcomes() {
    // R6 P1 regression: the executor route reports the same status
    // vocabulary as the handoff path — never "completed" for a
    // failed, timed out, or unstarted execution.
    let finished = |code: i32| {
        Ok(ReadonlyPipelineOutput {
            exit_code: Some(code),
            stdout: String::new(),
            stderr: String::new(),
        })
    };
    assert_eq!(
        readonly_compound_completion_status(&finished(0), "pwd && df -h"),
        "completed"
    );
    assert_eq!(
        readonly_compound_completion_status(&finished(2), "ls missing && pwd"),
        "failed"
    );
    assert_eq!(
        readonly_compound_completion_status(&finished(127), "pwd && df -h"),
        "failed"
    );
    assert_eq!(
        readonly_compound_completion_status(&finished(130), "pwd && df -h"),
        "interrupted"
    );
    assert_eq!(
        readonly_compound_completion_status(
            &Err(ReadonlyPipelineError {
                reason: "stage-timeout",
                detail: "sleep 2".to_string(),
            }),
            "pwd && df -h"
        ),
        "timed_out"
    );
    assert_eq!(
        readonly_compound_completion_status(
            &Err(ReadonlyPipelineError {
                reason: "executor-spawn",
                detail: "denied".to_string(),
            }),
            "pwd && df -h"
        ),
        "not_executed"
    );
}

#[test]
fn auto_mode_reports_failed_status_for_nonzero_compound() {
    // R6 P1 regression, production chain: an eligible compound
    // whose first segment exits non-zero must surface as failed —
    // not completed — in the provider-visible evidence.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    let run_request = compound_run_request();
    let mut output = Vec::new();

    let handled = render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event(
            "ls /cosh-1882-definitely-missing-dir && pwd",
        )],
        Some(&run_request),
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(handled);
    let evidence = state
        .evidence
        .latest_shell_command_completed()
        .expect("executor completion evidence");
    assert_eq!(evidence.status, "failed");
    assert_ne!(evidence.exit_code, 0);
}

#[test]
fn compound_completion_scrubs_control_split_secrets() {
    // R5 P1 regression: executor output bypasses the PTY capture
    // pipeline, so the completion must run the canonical control-
    // sequence cleaner BEFORE redaction — otherwise a NUL-split
    // secret (`api_\0key=...`) never matches the redaction patterns
    // yet renders as an ordinary assignment.
    let mut state = InlineState::default();
    let request = shell_request(ProviderShellRequestKind::LocalApproval, None, None);
    let output = crate::tools::readonly_pipeline::ReadonlyPipelineOutput {
        exit_code: Some(0),
        stdout: "api_\u{0}key=abcdef1234567890abcdef\n".to_string(),
        stderr: String::new(),
    };
    let evidence = record_readonly_compound_completion(
        &mut state,
        &request,
        "pwd && df -h",
        &output,
        std::path::Path::new("/tmp"),
        "completed",
        5,
    );
    assert_eq!(evidence.redaction_status, "excerpt_redacted");
}

#[test]
fn auto_mode_executes_when_request_cwd_is_unresolved() {
    // Regression from the real-provider acceptance rerun: cosh-core
    // control-permission requests can carry the "<unknown>" cwd
    // placeholder (no tracked command block). With zero command
    // activity, the shell's own prompt-time cwd report (the precmd
    // marker at the first prompt carries `$PWD`) says where the
    // shell sits, so the grant executes there — never in a guessed
    // process directory.
    let reported = std::env::temp_dir();
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        shell_prompt_cwd: Some(reported.display().to_string()),
        ..InlineState::default()
    };
    let mut output = Vec::new();

    let handled = render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(handled);
    let evidence = state
        .evidence
        .latest_shell_command_completed()
        .expect("executor completion evidence");
    assert_eq!(evidence.status, "completed");
    assert_eq!(evidence.exit_code, 0, "fallback cwd must execute");
    assert_eq!(
        evidence.cwd,
        reported.display().to_string(),
        "execution must use the shell-reported prompt cwd"
    );
}

#[test]
fn auto_mode_keeps_manual_flow_without_a_shell_cwd_report() {
    // A `cd` that produced no marker at all leaves the session with
    // zero observed activity AND no shell-side cwd report — the
    // absence of markers proves nothing about where the shell sits,
    // so an unknown request cwd must stay on the manual flow instead
    // of executing in a guessed directory.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    let mut output = Vec::new();

    render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(
        state.evidence.latest_shell_command_completed().is_none(),
        "a session without any shell cwd report must never auto-execute"
    );
}

#[test]
fn auto_mode_keeps_manual_flow_when_pty_input_follows_the_cwd_report() {
    // Freshness sequence: the initial prompt reported a directory,
    // then generic PTY input arrived — possibly a `cd` submitted
    // through a custom `accept-line` binding the byte-stream
    // heuristic cannot see — and its markers were lost entirely (no
    // CommandStarted/Completed/Failed and no fresh ShellReady). The
    // pre-input report no longer proves where the shell sits, so an
    // unknown request cwd must stay on the manual flow instead of
    // executing in the stale directory. Runs the real dispatch over
    // the cumulative event stream, then the bridge.
    let reported = std::env::temp_dir();
    let mut ready = ShellEvent::user_input_intercepted("session-1", "");
    ready.kind = ShellEventKind::ShellReady;
    ready.input = None;
    ready.cwd = Some(reported.display().to_string());
    let mut wrote = ShellEvent::user_input_intercepted("session-1", "");
    wrote.input = None;
    wrote.component = Some("shell_pty_input".to_string());
    wrote.message = Some("write".to_string());

    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    let mut output = Vec::new();
    crate::runtime::controller::render_inline_guidance(
        &[ready, wrote],
        &adapter,
        "bash",
        &mut state,
        &mut output,
    )
    .expect("dispatch cumulative events");
    assert_eq!(state.shell_prompt_cwd, None);

    render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(
        state.evidence.latest_shell_command_completed().is_none(),
        "a report invalidated by PTY input must never auto-execute"
    );
}

#[test]
fn auto_mode_keeps_manual_flow_when_the_shell_cwd_report_is_stale() {
    // The shell-reported prompt cwd is still validated: a report
    // naming a directory that no longer exists must not execute.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        shell_prompt_cwd: Some("/cosh-1882-stale-prompt-cwd".to_string()),
        ..InlineState::default()
    };
    let mut output = Vec::new();

    render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(
        state.evidence.latest_shell_command_completed().is_none(),
        "a stale shell cwd report must never auto-execute"
    );
}

/// A marker-tracked command block whose `end_cwd` is the shell's live
/// working directory.
fn session_block_with_end_cwd(end_cwd: &str) -> CommandBlock {
    CommandBlock {
        id: "cmd-live".to_string(),
        session_id: "session-1".to_string(),
        command: "cd somewhere".to_string(),
        origin: Default::default(),
        cwd: "/".to_string(),
        end_cwd: end_cwd.to_string(),
        started_at_ms: 0,
        ended_at_ms: 0,
        duration_ms: 0,
        exit_code: 0,
        status: CommandStatus::Completed,
        output: OutputRefs {
            terminal_output_ref: None,
            terminal_output_bytes: 0,
        },
        shell_environment_generation: None,
        audit_identity: None,
    }
}

#[test]
fn auto_mode_prefers_the_live_shell_cwd_over_the_process_cwd() {
    // R8: after the user cd'd away, the latest tracked command block
    // carries the shell's live cwd — the executor must run there, not
    // in the cosh process launch directory.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    state
        .session_blocks
        .push(session_block_with_end_cwd("/tmp"));
    let mut output = Vec::new();

    let handled = render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(handled);
    let evidence = state
        .evidence
        .latest_shell_command_completed()
        .expect("executor completion evidence");
    assert_eq!(evidence.cwd, "/tmp");
    assert_eq!(evidence.exit_code, 0);
}

#[test]
fn auto_mode_keeps_manual_flow_when_the_live_cwd_is_unverifiable() {
    // R8: a tracked shell cwd that no longer exists must not be
    // silently replaced with a guess — the request stays on the
    // manual AskUser flow and nothing executes.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    state
        .session_blocks
        .push(session_block_with_end_cwd("/cosh-1882-vanished-dir"));
    let mut output = Vec::new();

    render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(
        state.evidence.latest_shell_command_completed().is_none(),
        "unverifiable cwd must never auto-execute"
    );
}

#[test]
fn auto_mode_keeps_manual_flow_when_the_explicit_cwd_is_stale() {
    // R9: an explicitly provided request cwd that no longer exists is
    // never silently replaced by any fallback — the request stays on
    // the manual AskUser flow.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    let mut run_request = compound_run_request();
    run_request.command_block.cwd = "/cosh-1882-stale-explicit-cwd".to_string();
    let mut output = Vec::new();

    render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        Some(&run_request),
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(
        state.evidence.latest_shell_command_completed().is_none(),
        "stale explicit cwd must never auto-execute"
    );
}

#[test]
fn auto_mode_keeps_manual_flow_when_markers_were_incomplete() {
    // Command activity that produced ledger errors instead of
    // blocks (incomplete/unmatched markers) is not proof the shell
    // never cd'd — the prompt-cwd fallback needs positive evidence of
    // zero activity, so this session stays on the manual flow even
    // when an earlier prompt report is available.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        shell_command_activity_observed: true,
        shell_prompt_cwd: Some(std::env::temp_dir().display().to_string()),
        ..InlineState::default()
    };
    let mut output = Vec::new();

    render_auto_approved_tool(
        &mut state,
        &[compound_tool_call_event("pwd && df -h")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert!(
        state.evidence.latest_shell_command_completed().is_none(),
        "unproven session cwd must never fall back to the process cwd"
    );
}

#[test]
fn auto_mode_executor_accepts_expanded_readonly_forms() {
    // Issue #1882 executor widenings: a quoted separator is literal
    // argv rather than a connector, and a history-style token
    // stays literal argv, so both run through the executor. (The
    // newline-separated form is covered at the assessment and
    // executor levels; this ToolCall harness cannot carry a raw
    // newline inside a JSON string.)
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    for command in ["echo 'a && b' ; pwd", "echo !-2 && pwd"] {
        let mut state = InlineState {
            approval_mode: CoshApprovalMode::Auto,
            ..InlineState::default()
        };
        let run_request = compound_run_request();
        let mut output = Vec::new();

        let handled = render_auto_approved_tool(
            &mut state,
            &[compound_tool_call_event(command)],
            Some(&run_request),
            AgentRunOrigin::Standard,
            &mut output,
            &adapter,
        )
        .expect("render auto approval");

        assert!(handled, "{command}");
        assert!(
            state.control.shell_handoff().approved_is_empty(),
            "{command}"
        );
        let evidence = state
            .evidence
            .latest_shell_command_completed()
            .expect("executor completion evidence");
        assert_eq!(evidence.command, command);
        assert_eq!(evidence.exit_code, 0, "{command}");
        assert!(!evidence.provider_result_delivered, "{command}");
    }
}

#[test]
fn auto_mode_keeps_ineligible_compound_on_the_manual_path() {
    // Issue #1882 counter-cases: a segment without direct-readonly
    // evidence, an expansion token in argv, and a null-redirected
    // compound all fail plan building, so nothing is auto-approved,
    // executed, or recorded.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    for command in [
        "cd /tmp && git status",
        "echo $(pwd) && df -h",
        "pwd && df -h >/dev/null",
        "pwd\u{000c}&&\u{000c}df -h",
    ] {
        let mut state = InlineState {
            approval_mode: CoshApprovalMode::Auto,
            ..InlineState::default()
        };
        let mut output = Vec::new();

        render_auto_approved_tool(
            &mut state,
            &[compound_tool_call_event(command)],
            None,
            AgentRunOrigin::Standard,
            &mut output,
            &adapter,
        )
        .expect("render auto approval");

        assert!(
            state.control.shell_handoff().approved_is_empty(),
            "{command}"
        );
        assert!(
            state.evidence.latest_shell_command_completed().is_none(),
            "{command}"
        );
        assert!(state.approvals.requests.is_empty(), "{command}");
    }
}

#[test]
fn analysis_only_continuation_blocks_streamed_shell_tool_fallback() {
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    let governed = GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: "run-1".to_string(),
            tool_id: None,
            name: "run_shell_command".to_string(),
            input: r#"{"command":"df -h"}"#.to_string(),
        },
        reason: "visible streamed tool call".to_string(),
        display_text: "visible streamed tool call".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();

    let handled = render_auto_approved_tool(
        &mut state,
        &[governed],
        Some(&analysis_only_request()),
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    // #2639: refusing one event no longer claims the batch — that is what
    // used to strand the control approvals queued behind it. The refusal is
    // recorded as resolved instead, so nothing executes and no card asks the
    // user to approve a command the policy already turned down.
    assert!(!handled);
    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Denied
    );
    assert_eq!(
        state.approvals.requests[0].execution_path,
        Some("not_executed_shell_request_policy_local")
    );
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn trust_mode_routes_blocked_shell_request_batch_to_approval() {
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    let governed = ["run-1", "run-2"].map(|run_id| GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: run_id.to_string(),
            tool_id: None,
            name: "Bash".to_string(),
            input: "printf blocked\0binding".to_string(),
        },
        reason: "blocked shell binding".to_string(),
        display_text: "blocked shell binding".to_string(),
        auto_execute: false,
    });
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted approval");

    assert_eq!(state.approvals.requests.len(), 2);
    assert!(state.approvals.requests.iter().all(|request| {
        request.status == ApprovalRequestStatus::Pending
            && request
                .assessment
                .as_ref()
                .is_some_and(|assessment| assessment.execution == "block")
    }));
    assert_eq!(state.approvals.active_panel_id.as_deref(), Some("req-1"));
    assert!(state.approvals.active_panel_height > 0);
}

#[test]
fn trust_mode_keeps_unknown_provider_tool_pending() {
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-unknown".to_string(),
            tool_name: "CustomProviderTool".to_string(),
            tool_input: serde_json::json!({"operation": "mutate"}),
            tool_use_id: "toolu-unknown".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "unknown provider tool".to_string(),
        display_text: "unknown provider tool".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render unknown provider approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending
    );
    assert_eq!(
        state.approvals.requests[0].request_id.as_deref(),
        Some("ctrl-unknown")
    );
    let rendered = String::from_utf8(output).expect("approval output");
    assert!(
        rendered.contains("Outside the trusted tool catalog"),
        "{rendered}"
    );
}

#[test]
fn trust_mode_leaves_high_risk_shell_request_pending() {
    // #2064: Trust mode auto-approves ordinary commands, but an
    // irrecoverable one must still raise a per-dispatch approval card
    // and execute nothing.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: "run-1".to_string(),
            tool_id: None,
            name: "Bash".to_string(),
            input: r#"{"command":"reboot"}"#.to_string(),
        },
        reason: "irrecoverable command".to_string(),
        display_text: "irrecoverable command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted approval");

    assert_eq!(state.approvals.requests.len(), 1);
    let request = &state.approvals.requests[0];
    assert_eq!(request.status, ApprovalRequestStatus::Pending);
    assert_eq!(request.risk, "high");
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());

    // A repeated dispatch of the same irrecoverable command must prompt
    // again: the card stays pending, no trust key is minted, and nothing
    // is queued for execution (#2064).
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render repeated trusted approval");
    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending
    );
    assert!(state.control.shell_handoff().approved_is_empty());

    // High verdicts outside the irrecoverable class keep Trust mode's
    // auto-approval contract (the raw-CLI evidence scenario runs
    // `i=$((i+1))` under Trust mode; stalling it broke the flow).
    let shell_syntax = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: "run-1".to_string(),
            tool_id: None,
            name: "Bash".to_string(),
            input: r#"{"command":"i=$((i+1))"}"#.to_string(),
        },
        reason: "shell syntax".to_string(),
        display_text: "shell syntax".to_string(),
        auto_execute: false,
    }];
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &shell_syntax,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto-approved shell syntax");
    assert_eq!(state.approvals.requests.len(), 2);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending
    );
    assert_eq!(
        state.approvals.requests[1].status,
        ApprovalRequestStatus::Approved
    );
}

#[test]
fn auto_mode_preloaded_trust_key_does_not_auto_approve_high_risk() {
    // #2064: `trusted_commands` can preload a session trust key for an
    // irrecoverable command; the high-risk gate must still win over
    // the trust-key auto-approval branch.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("reboot").expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: "run-1".to_string(),
            tool_id: None,
            name: "Bash".to_string(),
            input: r#"{"command":"reboot"}"#.to_string(),
        },
        reason: "irrecoverable command".to_string(),
        display_text: "irrecoverable command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render auto approval");

    assert_eq!(state.approvals.requests.len(), 1);
    let request = &state.approvals.requests[0];
    assert_eq!(request.status, ApprovalRequestStatus::Pending);
    assert_eq!(request.risk, "high");
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn auto_mode_flushes_queued_blocked_approvals_before_an_early_return() {
    // A high-risk request queued earlier in the batch must still reach its
    // card when a later event ends the batch early (here: the readonly
    // compound executor), because the caller stops on `Ok(true)` and no
    // later pass paints a control-protocol tool call again.
    let dir = tempfile::tempdir().expect("isolated execution cwd");
    let cwd = dir.path().display().to_string();
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("queued-blocked-flush");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("reboot").expect("trust key"),
    );
    let mut run_request = compound_run_request();
    run_request.command_block.cwd = cwd.clone();
    run_request.command_block.end_cwd = cwd.clone();
    let governed = [
        compound_tool_call_event("reboot"),
        compound_tool_call_event("pwd && df -h"),
    ];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        Some(&run_request),
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render mixed auto batch");

    let blocked = state
        .approvals
        .requests
        .iter()
        .find(|request| request.preview.contains("reboot"))
        .expect("high-risk request recorded");
    assert_eq!(blocked.status, ApprovalRequestStatus::Pending);
    assert_eq!(
        state
            .approvals
            .requests
            .iter()
            .filter(|request| request.status == ApprovalRequestStatus::Approved)
            .count(),
        1,
        "the readonly compound must still execute through the executor"
    );
    assert_eq!(
        state.approvals.active_panel_id.as_deref(),
        Some(blocked.id.as_str())
    );
    assert!(state.control.shell_handoff().approved_is_empty());
}

/// A private per-test audit root that removes itself on drop.
///
/// `test_with_root` needs a real directory to open a segment writer in; without
/// it every auto-approval degrades to `blocked_audit_required` and a test can no
/// longer tell "the user was asked" from "the audit sink was missing". Bind this
/// before the `InlineState` holding the recorder so the recorder drops first.
struct TempAuditRoot(std::path::PathBuf);

impl TempAuditRoot {
    fn path(&self) -> &std::path::Path {
        &self.0
    }
}

impl Drop for TempAuditRoot {
    fn drop(&mut self) {
        let _ = std::fs::remove_dir_all(&self.0);
    }
}

fn unique_audit_root(label: &str) -> TempAuditRoot {
    let unique = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system time")
        .as_nanos();
    let root = std::env::temp_dir().join(format!(
        "cosh-shell-{label}-{}-{unique}",
        std::process::id()
    ));
    std::fs::create_dir_all(&root).expect("create audit root");
    #[cfg(unix)]
    {
        use std::os::unix::fs::PermissionsExt;
        std::fs::set_permissions(&root, std::fs::Permissions::from_mode(0o700))
            .expect("private audit root");
    }
    TempAuditRoot(root.canonicalize().expect("canonical audit root"))
}

#[test]
fn trusted_single_line_command_does_not_auto_approve_a_multiline_command() {
    // E01: a session trust key must stay bound to the command the user
    // actually approved. Folding every whitespace run made the two-line
    // command below share a key with the single-line `touch`, so trusting
    // either one silently authorized running the other.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-multiline");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("touch /tmp/staged touch /tmp/published")
            .expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "touch /tmp/staged\ntouch /tmp/published" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render multiline approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending
    );
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn trusted_command_does_not_auto_approve_a_dollar_prefixed_variant() {
    // The `$ ` display prefix is stripped exactly once, where the preview is
    // turned back into a command, and never again inside the trust key. A
    // second strip would let a trusted `echo hi` also approve a proposal whose
    // raw text is `$ echo hi`, i.e. a different program, so the variant must
    // keep its own key and ask.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-dollar-variant");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("echo hi").expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "$ echo hi" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render dollar-prefixed variant approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn trusted_dollar_prefixed_command_still_auto_approves_the_identical_command() {
    // Positive control for the test above: the prefixed text is a command like
    // any other, so trusting it verbatim must still auto-approve the identical
    // proposal. The fix binds keys exactly; it does not disable trust keys for
    // prefixed commands.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-dollar-exact");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("$ echo hi").expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "$ echo hi" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render identical prefixed approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    assert!(state.approvals.active_panel_id.is_none());
}

#[test]
fn trusted_command_does_not_auto_approve_a_unicode_whitespace_suffixed_variant() {
    // U+00A0 is a filename character in bash, not ignorable edge whitespace,
    // so trimming it would let a trusted `touch /tmp/cosh-e01-nbsp` approve a
    // proposal for `touch /tmp/cosh-e01-nbsp\u{00a0}` - a different path -
    // while the handoff executed the suffixed bytes. No edge byte is
    // normalized, so the variant must keep its own key and ask.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-nbsp-variant");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("touch /tmp/cosh-e01-nbsp")
            .expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "touch /tmp/cosh-e01-nbsp\u{00a0}" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render nbsp-suffixed approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn trusted_unicode_whitespace_suffixed_command_still_auto_approves_the_identical_command() {
    // Positive control for the test above: the suffixed bytes are a command
    // like any other, so trusting them verbatim must still auto-approve the
    // identical proposal. The fix preserves meaningful bytes; it does not
    // disable trust keys for commands that contain them.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-nbsp-exact");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("touch /tmp/cosh-e01-nbsp\u{00a0}")
            .expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "touch /tmp/cosh-e01-nbsp\u{00a0}" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render identical nbsp approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    assert!(state.approvals.active_panel_id.is_none());
}

#[test]
fn trusted_command_does_not_auto_approve_a_different_quoted_argument() {
    // Same defect through quoted whitespace: the two `sed` scripts below edit
    // different text, but one folded key covered both.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-quoted");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command(r#"sed -i "s/a b/X/" notes.txt"#)
            .expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "sed -i \"s/a  b/X/\" notes.txt" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render quoted-argument approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending
    );
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn trusted_command_still_auto_approves_the_identical_command() {
    // Positive control: binding the key to the exact command must not break
    // the feature the trust key exists for.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-identical");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("touch /tmp/staged").expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "touch /tmp/staged" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render identical-command approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    assert!(state.approvals.active_panel_id.is_none());
}

#[test]
fn trust_mode_surfaces_hook_followup_approval_after_auto_approved_tool() {
    // #1920 regression: after the trust path auto-approves the shell
    // tool call, the sandbox-bypass follow-up approval reuses the same
    // tool_use_id via the control protocol with hook_requires_approval
    // set; it must surface as a pending card instead of being dropped.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    let tool_call = GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: "run-1".to_string(),
            tool_id: Some("toolu-1".to_string()),
            name: "Bash".to_string(),
            input: r#"{"command":"echo ok"}"#.to_string(),
        },
        reason: "provider tool call".to_string(),
        display_text: "provider tool call".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[tool_call],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool call");
    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved
    );

    let followup = GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-2".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "echo ok" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: true,
            audit_ref: None,
        },
        reason: "sandbox bypass approval".to_string(),
        display_text: "sandbox bypass approval".to_string(),
        auto_execute: false,
    };
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[followup],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render hook follow-up approval");

    let pending = state
        .approvals
        .requests
        .iter()
        .find(|request| request.request_id.as_deref() == Some("ctrl-2"))
        .expect("hook follow-up approval must be recorded");
    assert_eq!(pending.status, ApprovalRequestStatus::Pending);
    assert!(pending.hook_requires_approval);
    assert_eq!(pending.tool_use_id.as_deref(), Some("toolu-1"));
    assert_eq!(
        state.approvals.active_panel_id.as_deref(),
        Some(pending.id.as_str())
    );
}

#[test]
fn shell_request_policy_denies_duplicate_host_executed_request() {
    let mut state = InlineState::default();
    state
        .control
        .provider_tool_mut()
        .claim_host_executed_shell_result("run-1", "ctrl-1", Some("toolu-1"))
        .expect("claim host result");
    let request = shell_request(
        ProviderShellRequestKind::ControlPermission,
        Some("ctrl-1"),
        Some("toolu-1"),
    );

    assert_eq!(
        shell_request_policy_decision(&state, None, &request),
        ShellRequestPolicyDecision::DenyDuplicateHostExecuted
    );

    let mut next_run_request = request;
    next_run_request.run_id = "run-2".to_string();
    assert_eq!(
        shell_request_policy_decision(&state, None, &next_run_request),
        ShellRequestPolicyDecision::Continue
    );
}

#[test]
fn shell_request_policy_denies_reentrant_fallback_after_handoff() {
    let mut state = InlineState::default();
    state.control.mark_provider_shell_handoff_run("run-1");
    let request = shell_request(
        ProviderShellRequestKind::StreamedToolCallFallback,
        None,
        None,
    );

    assert_eq!(
        shell_request_policy_decision(&state, None, &request),
        ShellRequestPolicyDecision::DenyAnalysisOnly
    );
}

#[test]
fn shell_request_policy_allows_new_control_shell_request() {
    let state = InlineState::default();
    let request = shell_request(
        ProviderShellRequestKind::ControlPermission,
        Some("ctrl-2"),
        Some("toolu-2"),
    );

    assert_eq!(
        shell_request_policy_decision(&state, None, &request),
        ShellRequestPolicyDecision::Continue
    );
}

fn shell_request(
    provider_shell_request_kind: ProviderShellRequestKind,
    request_id: Option<&str>,
    tool_use_id: Option<&str>,
) -> RuntimeApprovalRequest {
    RuntimeApprovalRequest {
        id: "req-1".to_string(),
        audit_ref: None,
        run_id: "run-1".to_string(),
        origin: AgentRunOrigin::Standard,
        session_id: "sess-1".to_string(),
        cwd: "/tmp".to_string(),
        source: "test",
        provider_shell_request_kind,
        kind: ApprovalRequestKind::Tool,
        subject: "run_shell_command".to_string(),
        preview: "$ df -h".to_string(),
        risk: "medium",
        request_id: request_id.map(str::to_string),
        tool_use_id: tool_use_id.map(str::to_string),
        tool_input: Some(serde_json::json!({ "command": "df -h" })),
        original_user_request: None,
        status: ApprovalRequestStatus::Approved,
        execution_path: None,
        command_block_id: None,
        redaction_status: None,
        assessment: None,
        hook_requires_approval: false,
        hook_warnings: Vec::new(),
    }
}

fn replayed_shell_request(tool_use_id: Option<&str>) -> RuntimeApprovalRequest {
    RuntimeApprovalRequest {
        id: "req-replay".to_string(),
        audit_ref: None,
        run_id: "run-1".to_string(),
        origin: AgentRunOrigin::Standard,
        session_id: "sess-1".to_string(),
        cwd: "/tmp".to_string(),
        source: "provider-tool-call",
        provider_shell_request_kind: ProviderShellRequestKind::StreamedToolCallFallback,
        kind: ApprovalRequestKind::Tool,
        subject: "run_shell_command".to_string(),
        preview: "$ reboot".to_string(),
        risk: "high",
        request_id: None,
        tool_use_id: tool_use_id.map(str::to_string),
        tool_input: None,
        original_user_request: None,
        status: ApprovalRequestStatus::Pending,
        execution_path: None,
        command_block_id: None,
        redaction_status: None,
        assessment: None,
        hook_requires_approval: false,
        hook_warnings: Vec::new(),
    }
}

fn journal_entry_for(
    request: &RuntimeApprovalRequest,
    actor: &'static str,
) -> RuntimeApprovalJournalEntry {
    RuntimeApprovalJournalEntry {
        id: "req-1".to_string(),
        audit_ref: None,
        run_id: request.run_id.clone(),
        source: request.source,
        kind: request.kind,
        subject: request.subject.clone(),
        preview: request.preview.clone(),
        preview_hash: String::new(),
        risk: request.risk,
        request_id: None,
        tool_use_id: request.tool_use_id.clone(),
        actor,
        decision: ApprovalRequestStatus::Approved,
        execution_path: None,
        command_block_id: None,
        redaction_status: None,
        assessment: None,
    }
}

/// Replay receipts echo the actual resolution (#2064): a manual Allow
/// reads Approved, turn consent reads the turn title, and without a
/// matching journal record the title falls back to Auto-approved.
#[test]
fn replayed_shell_receipt_title_reflects_actual_resolution() {
    let request = replayed_shell_request(Some("toolu-1"));

    let mut state = InlineState::default();
    state
        .approvals
        .journal
        .push(journal_entry_for(&request, "user"));
    assert_eq!(
        completed_provider_native_shell_title(&state, &request),
        MessageId::ApprovalResolutionApprovedTitle
    );

    let mut state = InlineState::default();
    state
        .approvals
        .journal
        .push(journal_entry_for(&request, "batch_consent"));
    assert_eq!(
        completed_provider_native_shell_title(&state, &request),
        MessageId::ApprovalResolutionTurnApprovedTitle
    );

    // agent-auto resolution and empty journal both stay Auto-approved.
    let mut state = InlineState::default();
    state
        .approvals
        .journal
        .push(journal_entry_for(&request, "agent-auto"));
    assert_eq!(
        completed_provider_native_shell_title(&state, &request),
        MessageId::ApprovalResolutionAutoApprovedTitle
    );
    assert_eq!(
        completed_provider_native_shell_title(&InlineState::default(), &request),
        MessageId::ApprovalResolutionAutoApprovedTitle
    );

    // Without tool ids the preview anchors the match.
    let request = replayed_shell_request(None);
    let mut state = InlineState::default();
    state
        .approvals
        .journal
        .push(journal_entry_for(&request, "user"));
    assert_eq!(
        completed_provider_native_shell_title(&state, &request),
        MessageId::ApprovalResolutionApprovedTitle
    );
}

#[test]
fn carried_system_control_defeats_trust_key_and_trust_mode() {
    // #2064 rounds 6-7: a payload hiding a system-control program —
    // carried (`sh -c 'sudo reboot'`), a whole-machine systemctl verb,
    // or an opaque carried construct that fails closed as Unresolved
    // (`sh -c 'echo $(reboot)'`) — must hit the gate on every dispatch.
    // A session trust key minted for the exact form, and Trust mode,
    // both leave a pending card, and a repeat dispatch prompts again
    // instead of running silently through the key.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    for command in [
        "sh -c 'sudo reboot'",
        "systemctl reboot",
        "sh -c 'echo $(reboot)'",
        "reboot > boot.log",
        ">boot.log reboot",
        "echo $(echo ')'; reboot)",
        "echo $(echo $(date); reboot)",
        "echo $(if true; then reboot; fi)",
        "echo $(true;reboot)",
        "reboot >boot.log # don't",
        r"touch a\",
    ] {
        for (approval_mode, label) in [
            (CoshApprovalMode::Auto, "auto"),
            (CoshApprovalMode::Trust, "trust"),
        ] {
            let mut state = InlineState {
                approval_mode,
                ..InlineState::default()
            };
            state.control.trust.trust_session_command(
                crate::approval::handoff::trust_key_from_command(command).expect("trust key"),
            );
            let governed = [GovernedEvent {
                decision: GovernanceDecision::Display,
                policy_decision: GovernancePolicyDecision::NeedsUserApproval,
                event: AgentEvent::ToolCall {
                    run_id: "run-1".to_string(),
                    tool_id: None,
                    name: "Bash".to_string(),
                    input: serde_json::json!({ "command": command }).to_string(),
                },
                reason: "irrecoverable command".to_string(),
                display_text: "irrecoverable command".to_string(),
                auto_execute: false,
            }];
            for dispatch in 0..2 {
                let mut output = Vec::new();
                crate::agent::events::render_agent_structured_events(
                    &mut state,
                    &governed,
                    None,
                    AgentRunOrigin::Standard,
                    &mut output,
                    &adapter,
                )
                .expect("render carried system-control dispatch");
                assert_eq!(
                    state.approvals.requests.len(),
                    1,
                    "{command}: {label} dispatch {dispatch}"
                );
                assert_eq!(
                    state.approvals.requests[0].status,
                    ApprovalRequestStatus::Pending,
                    "{command}: {label} dispatch {dispatch}"
                );
                assert_eq!(state.approvals.requests[0].risk, "high");
                assert!(
                    state.control.shell_handoff().approved_is_empty(),
                    "{command}: {label} dispatch {dispatch}"
                );
            }
        }
    }
}

fn streamed_bash_tool_call() -> GovernedEvent {
    GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolCall {
            run_id: "run-1".to_string(),
            tool_id: Some("toolu-staged".to_string()),
            name: "Bash".to_string(),
            input: r#"{"command":"echo staged"}"#.to_string(),
        },
        reason: "grace-released staged tool call".to_string(),
        display_text: "grace-released staged tool call".to_string(),
        auto_execute: false,
    }
}

fn active_run_with_provider(provider_name: &'static str) -> crate::agent::run::ActiveAgentRun {
    let (mut active_run, _approval_rx) =
        crate::agent::run::test_support::test_active_run_with_id("run-1");
    active_run.provider_name = provider_name;
    active_run
}

#[test]
fn cosh_core_grace_released_tool_call_with_block_verdict_journals_rejection() {
    // #2156: the hook verdict arrives inside the staging window as a block
    // and the core releases the normalized provider-native error result
    // ("Blocked by hook: ..."); the staged call must be journaled as a
    // rejection, never replayed as auto-approved and executed.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("cosh-core"));
    // The activity path already surfaced the core's block verdict marker.
    state
        .control
        .mark_provider_hook_blocked_result("run-1", "toolu-staged");
    state
        .control
        .mark_provider_shell_transcript_seen("run-1", "toolu-staged");
    let mut output = Vec::new();

    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool");

    let entry = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
        .expect("the blocked staged call must be journaled");
    assert_eq!(entry.decision, ApprovalRequestStatus::Blocked);
    assert_eq!(entry.execution_path, Some("hook_block"));
    assert!(
        state
            .approvals
            .journal
            .iter()
            .all(|entry| entry.tool_use_id.as_deref() != Some("toolu-staged")
                || entry.decision != ApprovalRequestStatus::Approved),
        "a hook-blocked staged call must never journal an approval"
    );
    let rendered = String::from_utf8(output).expect("utf8");
    assert!(
        !rendered.contains("Auto-approved"),
        "a hook-blocked staged call must not render an approval card: {rendered}"
    );
    assert!(
        state.control.shell_handoff().approved_is_empty(),
        "no handoff may be queued for a hook-blocked staged call"
    );
}

#[test]
fn hook_block_detection_keys_on_the_wire_verdict_marker() {
    // #2156: every fail-closed morphology (raw block/deny/reject, hook
    // failures, message-less blocks) reaches the shell as one machine-readable
    // wire marker, surfaced through ToolHookVerdict into the blocked-result
    // flag. Detection keys on the flag, not on result text.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("cosh-core"));
    state
        .control
        .mark_provider_hook_blocked_result("run-1", "toolu-staged");
    let mut output = Vec::new();

    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool");

    let entry = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
        .expect("the blocked call must be journaled");
    assert_eq!(entry.decision, ApprovalRequestStatus::Blocked);
    assert_eq!(entry.execution_path, Some("hook_block"));
}

#[test]
fn command_output_cannot_forge_a_hook_block() {
    // A real command whose own output begins with the hook-block text must
    // still journal as approved and executed: only the machine-readable wire
    // marker may route to the rejection journal (#2156 review).
    for text in [
        "Blocked by hook: no touch",              // forged reason shape
        "Blocked by hook: Hook failure: timeout", // forged failure shape
        "Blocked by hook: Blocked by hook",       // forged empty-reason shape
        "  Blocked by hook: leading whitespace",
    ] {
        let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
        let mut state = InlineState {
            approval_mode: CoshApprovalMode::Trust,
            ..InlineState::default()
        };
        state.agent_run.active = Some(active_run_with_provider("cosh-core"));
        state
            .control
            .record_provider_tool_output_delta("run-1", "toolu-staged", "stderr", text);
        state
            .control
            .mark_provider_shell_transcript_seen("run-1", "toolu-staged");
        let mut output = Vec::new();

        render_trusted_tool(
            &mut state,
            &[streamed_bash_tool_call()],
            None,
            AgentRunOrigin::Standard,
            &mut output,
            &adapter,
        )
        .expect("render trusted tool");

        let entry = state
            .approvals
            .journal
            .iter()
            .find(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
            .unwrap_or_else(|| panic!("{text}: the executed call must be journaled"));
        assert_eq!(entry.decision, ApprovalRequestStatus::Approved, "{text}");
        assert_eq!(
            entry.execution_path,
            Some("provider_native_shell_tool_execution"),
            "{text}"
        );
    }
}

#[test]
fn late_allow_verdict_reconciles_the_provisional_staged_entry() {
    // #2156: the hook takes longer than the 200 ms grace, so M3 journals the
    // provisional staged_unresolved first; the late can_use_tool verdict then
    // approves and executes. The journal must end with exactly one terminal
    // entry that matches what actually happened — not a contradictory
    // Blocked+Approved pair.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("cosh-core"));
    let mut output = Vec::new();

    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool");
    let provisional = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
        .expect("M3 must journal the desync");
    assert_eq!(provisional.execution_path, Some("staged_unresolved"));

    // The late control-channel verdict arrives and trust auto-approves it.
    let late_request = shell_request(
        ProviderShellRequestKind::ControlPermission,
        Some("ctrl-late"),
        Some("toolu-staged"),
    );
    crate::approval::requests::record_auto_approved_request(&mut state, late_request, true);

    let entries = state
        .approvals
        .journal
        .iter()
        .filter(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
        .count();
    assert_eq!(
        entries, 1,
        "each tool_use_id must have exactly one terminal journal entry"
    );
    let entry = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
        .expect("the reconciled entry");
    assert_eq!(entry.decision, ApprovalRequestStatus::Approved);
    assert_eq!(
        entry.execution_path,
        Some("staged_resolved_late_verdict"),
        "the reconciled entry keeps the late-verdict provenance"
    );
}

#[test]
fn native_shell_replay_keeps_same_numbered_staged_metadata() {
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("cosh-core"));
    let mut staged = shell_request(
        ProviderShellRequestKind::ControlPermission,
        Some("ctrl-other"),
        Some("toolu-other"),
    );
    staged.redaction_status = Some("ref_only");
    crate::approval::requests::record_staged_unresolved_request(&mut state, staged);
    state
        .control
        .mark_provider_shell_transcript_seen("run-1", "toolu-staged");

    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut Vec::new(),
        &AdapterInstance::QwenCli(QwenCliAdapter::default()),
    )
    .expect("render trusted tool");

    let journal = &state.approvals.journal;
    assert_eq!(journal.len(), 2);
    assert_eq!(journal[0].id, journal[1].id);
    assert_eq!(journal[0].execution_path, Some("staged_unresolved"));
    assert_eq!(journal[0].redaction_status, Some("ref_only"));
    assert_eq!(
        journal[1].execution_path,
        Some("provider_native_shell_tool_execution")
    );
    let stored = &state.approvals.requests[0];
    assert_eq!(stored.execution_path, journal[1].execution_path);
    assert_eq!(stored.redaction_status, journal[1].redaction_status);
}

#[test]
fn executed_but_failed_result_still_journals_the_approval() {
    // A genuinely executed command that failed (nonzero exit) keeps the
    // completed-replay semantics: it was approved and did run. Only the
    // core's normalized block marker routes to the rejection journal.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("cosh-core"));
    state.control.record_provider_tool_output_delta(
        "run-1",
        "toolu-staged",
        "stderr",
        "permission denied",
    );
    state
        .control
        .mark_provider_shell_transcript_seen("run-1", "toolu-staged");
    let mut output = Vec::new();

    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool");

    let entry = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
        .expect("the executed call must be journaled");
    assert_eq!(entry.decision, ApprovalRequestStatus::Approved);
    assert_eq!(
        entry.execution_path,
        Some("provider_native_shell_tool_execution")
    );
}

#[test]
fn late_verdict_reconcile_is_scoped_to_its_own_run() {
    // #2156: two consecutive runs can reuse the same tool id; a late verdict
    // from the newer run must never rewrite the older run's provisional
    // entry, and each run keeps its own terminal state.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("cosh-core"));
    let mut output = Vec::new();

    // Run 1 leaves a provisional staged_unresolved entry for the shared id.
    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool");

    // A new run starts; its late verdict arrives for the same tool id.
    if let Some(active) = state.agent_run.active.as_mut() {
        active.request.id = "run-2".to_string();
    }
    let late_request = RuntimeApprovalRequest {
        run_id: "run-2".to_string(),
        ..shell_request(
            ProviderShellRequestKind::ControlPermission,
            Some("ctrl-late"),
            Some("toolu-staged"),
        )
    };
    crate::approval::requests::record_auto_approved_request(&mut state, late_request, true);

    let run1 = state
        .approvals
        .journal
        .iter()
        .find(|entry| {
            entry.run_id == "run-1" && entry.tool_use_id.as_deref() == Some("toolu-staged")
        })
        .expect("run-1 provisional entry must remain");
    assert_eq!(run1.decision, ApprovalRequestStatus::Blocked);
    assert_eq!(
        run1.execution_path,
        Some("staged_unresolved"),
        "the older run's provisional entry must not be rewritten by another run"
    );
    let run2 = state
        .approvals
        .journal
        .iter()
        .find(|entry| {
            entry.run_id == "run-2" && entry.tool_use_id.as_deref() == Some("toolu-staged")
        })
        .expect("run-2 must journal its own terminal approval");
    assert_eq!(run2.decision, ApprovalRequestStatus::Approved);
}

#[test]
fn cosh_core_grace_released_tool_call_never_executes() {
    // M3 (#2067): under cosh-core a bare grace-released ToolCall has no
    // core-visible verdict; it must be journaled as staged_unresolved
    // instead of auto-approved or handed off.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("cosh-core"));
    let mut output = Vec::new();

    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool");

    assert!(
        state.approvals.requests.is_empty(),
        "no approval request may be created for an unresolved staged call"
    );
    assert!(
        state.control.shell_handoff().approved_is_empty(),
        "no handoff may be queued for an unresolved staged call"
    );
    let entry = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.tool_use_id.as_deref() == Some("toolu-staged"))
        .expect("the desync must be journaled");
    assert_eq!(entry.execution_path, Some("staged_unresolved"));
}

#[test]
fn non_cosh_core_grace_released_tool_call_keeps_legacy_fallback() {
    // I4/R4: claude/qwen report control_protocol but have no core verdict
    // channel, so their grace-release fallback must keep auto-approving.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        ..InlineState::default()
    };
    state.agent_run.active = Some(active_run_with_provider("qwen"));
    let mut output = Vec::new();

    render_trusted_tool(
        &mut state,
        &[streamed_bash_tool_call()],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted tool");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved
    );
    assert!(
        state
            .approvals
            .journal
            .iter()
            .all(|entry| entry.execution_path != Some("staged_unresolved")),
        "the M3 guard must not reach non-cosh-core drivers"
    );
}

#[test]
fn command_that_failed_after_a_possible_effect_requires_a_fresh_approval() {
    // E05 end to end: the same command is auto-approved while its trust key
    // lives, then ends failed (so its effect state is uncertain), and the next
    // attempt must raise a card again instead of replaying on the old approval.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    // A private audit root, so the auto-approval path can open a real segment
    // writer. Without it every auto-approval degrades to
    // `blocked_audit_required` and the test cannot tell "the user was asked"
    // from "the audit sink was missing".
    //
    // The root is owned by an RAII guard so the closed segment tree is removed
    // even when an assertion panics. The guard is declared before `state` so
    // the recorder, which keeps the segment writer open inside the directory,
    // drops first.
    struct ScratchAuditRoot(std::path::PathBuf);
    impl Drop for ScratchAuditRoot {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let audit_root = ScratchAuditRoot({
        let dir = std::env::temp_dir().join(format!(
            "cosh-shell-e05-reapproval-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system time")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create audit root");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
                .expect("private audit root");
        }
        dir.canonicalize().expect("canonical audit root")
    });
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            &audit_root.0,
        )),
        ..InlineState::default()
    };
    let command = "touch /tmp/cosh-e05-effect";
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command(command).expect("trust key"),
    );
    let dispatch = |attempt: usize| GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: format!("ctrl-e05-{attempt}"),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": command }),
            tool_use_id: format!("toolu-e05-{attempt}"),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(1)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render first dispatch");
    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved,
        "precondition: the trusted command is auto-approved before it fails"
    );

    let handoff = ShellHandoffRequest::new(
        command,
        format!("$ {command}"),
        "provider-tool-call",
        "agent",
        "req-e05",
        "run-1",
        10,
    )
    .expect("handoff");
    let block = CommandBlock {
        id: "cmd-e05".to_string(),
        session_id: "e05-session".to_string(),
        command: command.to_string(),
        origin: Default::default(),
        cwd: "/repo".to_string(),
        end_cwd: "/repo".to_string(),
        started_at_ms: 10,
        ended_at_ms: 20,
        duration_ms: 10,
        exit_code: 1,
        status: CommandStatus::Completed,
        output: OutputRefs {
            terminal_output_ref: None,
            terminal_output_bytes: 0,
        },
        shell_environment_generation: None,
        audit_identity: None,
    };
    crate::runtime::evidence_delivery::record_shell_handoff_completion(
        &mut state, &handoff, &block, "failed",
    );

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(2)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render retry dispatch");

    assert_eq!(state.approvals.requests.len(), 2);
    assert_eq!(
        state.approvals.requests[1].status,
        ApprovalRequestStatus::Pending,
        "a retry after an uncertain effect must ask again"
    );
    assert!(state.approvals.active_panel_id.is_some());
}

#[test]
fn turn_consent_does_not_sweep_a_retry_after_an_uncertain_effect() {
    // `ApproveTurn` consents the whole run, so a command whose earlier attempt
    // ended failed or untracked has to be excluded from that consent.
    // Revoking its session key alone is not enough: the run-level sweep does
    // not consult session keys, so a retry with a fresh request id in the same
    // run would still be swept into an approval without a card - the blind
    // replay this change exists to close, and the configuration in which the
    // delivered "ask for a fresh approval" notice was not enforced.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    struct ScratchAuditRoot(std::path::PathBuf);
    impl Drop for ScratchAuditRoot {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let audit_root = ScratchAuditRoot({
        let dir = std::env::temp_dir().join(format!(
            "cosh-shell-e05-turnconsent-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system time")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create audit root");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
                .expect("private audit root");
        }
        dir.canonicalize().expect("canonical audit root")
    });
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            &audit_root.0,
        )),
        ..InlineState::default()
    };
    let command = "touch /tmp/cosh-e05-turnconsent";
    let dispatch = |attempt: usize| GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-tc".to_string(),
            request_id: format!("ctrl-tc-{attempt}"),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": command }),
            tool_use_id: format!("toolu-tc-{attempt}"),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(1)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render first dispatch");
    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending,
        "precondition: without consent the first dispatch asks"
    );

    // The user grants turn-scope consent through the production resolution
    // entry, exactly as the approval panel does.
    crate::approval::resolution::apply_approval_decision(
        &mut state,
        0,
        crate::parser::ApprovalCommandKind::ApproveTurn,
    )
    .expect("turn consent");
    assert_eq!(state.control.trust.run_batch_consent(), Some("run-tc"));
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved
    );

    // The consented command ends failed: its effect state is uncertain.
    let handoff = ShellHandoffRequest::new(
        command,
        format!("$ {command}"),
        "provider-tool-call",
        "agent",
        "req-tc",
        "run-tc",
        10,
    )
    .expect("handoff");
    let block = CommandBlock {
        id: "cmd-tc".to_string(),
        session_id: "tc-session".to_string(),
        command: command.to_string(),
        origin: Default::default(),
        cwd: "/repo".to_string(),
        end_cwd: "/repo".to_string(),
        started_at_ms: 10,
        ended_at_ms: 20,
        duration_ms: 10,
        exit_code: 1,
        status: CommandStatus::Completed,
        output: OutputRefs {
            terminal_output_ref: None,
            terminal_output_bytes: 0,
        },
        shell_environment_generation: None,
        audit_identity: None,
    };
    crate::runtime::evidence_delivery::record_shell_handoff_completion(
        &mut state, &handoff, &block, "failed",
    );

    // A retry with a fresh request identity in the same consented run must
    // raise a card again; the run consent must not sweep it.
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(2)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render retry dispatch");

    assert_eq!(state.approvals.requests.len(), 2);
    assert_eq!(
        state.approvals.requests[1].status,
        ApprovalRequestStatus::Pending,
        "run consent must not sweep a retry whose earlier attempt left the effect uncertain"
    );
    assert!(state.approvals.active_panel_id.is_some());
}

#[test]
fn turn_consent_sweeps_a_cmd_shaped_command_unless_its_effect_is_uncertain() {
    // A `{"cmd": ...}` tool input displays the serialized object as its preview
    // (`presentation_bash` reads only the `command` key) while the handoff
    // executes the `cmd` value. The uncertain-effect block is keyed by the
    // executed command, so a preview-derived sweep lookup misses it and
    // ApproveTurn replays a command nobody can account for. The same shape
    // without an uncertain effect must still be swept, so the lookup cannot be
    // satisfied by failing closed on every `cmd` request.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    struct ScratchAuditRoot(std::path::PathBuf);
    impl Drop for ScratchAuditRoot {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let audit_root = ScratchAuditRoot({
        let dir = std::env::temp_dir().join(format!(
            "cosh-shell-e05-cmdshape-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system time")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create audit root");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
                .expect("private audit root");
        }
        dir.canonicalize().expect("canonical audit root")
    });
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            &audit_root.0,
        )),
        ..InlineState::default()
    };
    let command = "touch /tmp/cosh-e05-cmdshape";
    let dispatch = |slot: &str, command: &str| GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-cmd".to_string(),
            request_id: format!("ctrl-cmd-{slot}"),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "cmd": command }),
            tool_use_id: format!("toolu-cmd-{slot}"),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch("1", command)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render cmd-shaped dispatch");
    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending,
        "precondition: without consent the cmd-shaped dispatch asks"
    );
    assert!(
        state.approvals.requests[0].preview.contains("\"cmd\""),
        "the display preview of a cmd-shaped input is the serialized object, \
         not the executed command: {}",
        state.approvals.requests[0].preview
    );

    crate::approval::resolution::apply_approval_decision(
        &mut state,
        0,
        crate::parser::ApprovalCommandKind::ApproveTurn,
    )
    .expect("turn consent");
    assert_eq!(state.control.trust.run_batch_consent(), Some("run-cmd"));

    // The command a handoff executes for this request comes from the production
    // derivation: for the `cmd` shape it is the `cmd` value, not the serialized
    // object the card displays. That value is what the uncertain-effect path
    // keys the block by.
    let executed =
        crate::approval::handoff::shell_handoff_command_from_request(&state.approvals.requests[0])
            .expect("cmd-shaped request yields its executable command");
    assert_eq!(executed, command);
    let handoff = ShellHandoffRequest::new(
        executed.clone(),
        format!("$ {executed}"),
        "provider-tool-call",
        "agent",
        "req-cmd",
        "run-cmd",
        10,
    )
    .expect("handoff");

    // Positive control: another cmd-shaped command in the same consented run,
    // with no uncertain effect behind it, is still swept.
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch("2", "touch /tmp/cosh-e05-cmdshape-other")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render control dispatch");
    assert_eq!(
        state.approvals.requests[1].status,
        ApprovalRequestStatus::Approved,
        "turn consent still covers a cmd-shaped command whose effect is not uncertain"
    );

    let block = CommandBlock {
        id: "cmd-cmdshape".to_string(),
        session_id: "cmd-session".to_string(),
        command: command.to_string(),
        origin: Default::default(),
        cwd: "/repo".to_string(),
        end_cwd: "/repo".to_string(),
        started_at_ms: 10,
        ended_at_ms: 20,
        duration_ms: 10,
        exit_code: 1,
        status: CommandStatus::Completed,
        output: OutputRefs {
            terminal_output_ref: None,
            terminal_output_bytes: 0,
        },
        shell_environment_generation: None,
        audit_identity: None,
    };
    crate::runtime::evidence_delivery::record_shell_handoff_completion(
        &mut state, &handoff, &block, "failed",
    );

    // A retry of that command with fresh request identities must keep its card.
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch("3", command)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render cmd-shaped retry");

    assert_eq!(state.approvals.requests.len(), 3);
    assert_eq!(
        state.approvals.requests[2].status,
        ApprovalRequestStatus::Pending,
        "turn consent must not sweep a cmd-shaped retry whose earlier attempt \
         left the effect uncertain"
    );
    assert!(state.approvals.active_panel_id.is_some());
    let blocked_key = crate::approval::handoff::trust_key_from_command(command).expect("trust key");
    assert!(
        state
            .control
            .trust
            .is_blocked_for_turn_consent(&state.approvals.requests[2].run_id, &blocked_key),
        "the block is keyed by the executed command, not by the display preview"
    );
}

#[test]
fn turn_consent_block_lookup_normalizes_like_the_stored_key() {
    // The block set is keyed by `trust_key_from_command`, so the sweep lookup
    // has to derive its key through the same functions the store uses.
    // Comparing preview text instead would miss the block for any spelling the
    // key normalizes (repeated spaces, tabs) and let turn consent sweep the
    // retry. Commands with interior repeated-space and tab forms are blocked
    // by a failed attempt and retried with fresh request identities; both
    // retries must keep their card.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    struct ScratchAuditRoot(std::path::PathBuf);
    impl Drop for ScratchAuditRoot {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let audit_root = ScratchAuditRoot({
        let dir = std::env::temp_dir().join(format!(
            "cosh-shell-e05-blocknorm-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system time")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create audit root");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
                .expect("private audit root");
        }
        dir.canonicalize().expect("canonical audit root")
    });
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            &audit_root.0,
        )),
        ..InlineState::default()
    };
    let spaced = "touch  /tmp/cosh-e05-blocknorm-spaced";
    let tabbed = "touch\t/tmp/cosh-e05-blocknorm-tabbed";
    let dispatch = |attempt: usize, command: &str| GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-bn".to_string(),
            request_id: format!("ctrl-bn-{attempt}"),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": command }),
            tool_use_id: format!("toolu-bn-{attempt}"),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(1, spaced)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render spaced first dispatch");
    crate::approval::resolution::apply_approval_decision(
        &mut state,
        0,
        crate::parser::ApprovalCommandKind::ApproveTurn,
    )
    .expect("turn consent");
    assert_eq!(state.control.trust.run_batch_consent(), Some("run-bn"));

    let handoff = |command: &str, id: &str| {
        ShellHandoffRequest::new(
            command,
            format!("$ {command}"),
            "provider-tool-call",
            "agent",
            id,
            "run-bn",
            10,
        )
        .expect("handoff")
    };
    let block = |command: &str, id: &str| CommandBlock {
        id: id.to_string(),
        session_id: "bn-session".to_string(),
        command: command.to_string(),
        origin: Default::default(),
        cwd: "/repo".to_string(),
        end_cwd: "/repo".to_string(),
        started_at_ms: 10,
        ended_at_ms: 20,
        duration_ms: 10,
        exit_code: 1,
        status: CommandStatus::Completed,
        output: OutputRefs {
            terminal_output_ref: None,
            terminal_output_bytes: 0,
        },
        shell_environment_generation: None,
        audit_identity: None,
    };
    crate::runtime::evidence_delivery::record_shell_handoff_completion(
        &mut state,
        &handoff(spaced, "req-bn-1"),
        &block(spaced, "cmd-bn-1"),
        "failed",
    );

    // Retry of the repeated-space command: same bytes, fresh identity.
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(2, spaced)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render spaced retry");
    assert_eq!(
        state.approvals.requests[1].status,
        ApprovalRequestStatus::Pending,
        "a repeated-space retry of a blocked command must not be swept"
    );

    // Same for the tab-separated form: blocked by its own failed attempt.
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(3, tabbed)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render tabbed first dispatch");
    let tabbed_index = state.approvals.requests.len() - 1;
    crate::approval::resolution::apply_approval_decision(
        &mut state,
        tabbed_index,
        crate::parser::ApprovalCommandKind::Approve,
    )
    .expect("one-shot approval for the tabbed command");
    crate::runtime::evidence_delivery::record_shell_handoff_completion(
        &mut state,
        &handoff(tabbed, "req-bn-2"),
        &block(tabbed, "cmd-bn-2"),
        "failed",
    );
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch(4, tabbed)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render tabbed retry");
    assert_eq!(
        state.approvals.requests[state.approvals.requests.len() - 1].status,
        ApprovalRequestStatus::Pending,
        "a tab-separated retry of a blocked command must not be swept"
    );
    assert!(state.approvals.active_panel_id.is_some());
}

/// Runs the real chain for one completion status: a `{"cmd": ...}` control
/// request raises a card, the user picks AlwaysTrust on it, the handoff that
/// authorization produces ends with `status`, and the same command is proposed
/// again under fresh request identities. Returns the retry's approval status and
/// whether the minted session key survived the completion.
fn cmd_shape_always_trust_then(status: &'static str) -> (ApprovalRequestStatus, bool) {
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    struct ScratchAuditRoot(std::path::PathBuf);
    impl Drop for ScratchAuditRoot {
        fn drop(&mut self) {
            let _ = std::fs::remove_dir_all(&self.0);
        }
    }
    let audit_root = ScratchAuditRoot({
        let dir = std::env::temp_dir().join(format!(
            "cosh-shell-s1-cmdtrust-{}-{}",
            std::process::id(),
            std::time::SystemTime::now()
                .duration_since(std::time::UNIX_EPOCH)
                .expect("system time")
                .as_nanos()
        ));
        std::fs::create_dir_all(&dir).expect("create audit root");
        #[cfg(unix)]
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(&dir, std::fs::Permissions::from_mode(0o700))
                .expect("private audit root");
        }
        dir.canonicalize().expect("canonical audit root")
    });
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            &audit_root.0,
        )),
        ..InlineState::default()
    };
    let command = "touch /tmp/cosh-s1-cmdtrust";
    let dispatch = |slot: &str| GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-s1".to_string(),
            request_id: format!("ctrl-s1-{slot}"),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "cmd": command }),
            tool_use_id: format!("toolu-s1-{slot}"),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch("1")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render first dispatch");
    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending,
        "precondition: an untrusted cmd-shaped request raises a card"
    );

    crate::approval::resolution::apply_approval_decision(
        &mut state,
        0,
        crate::parser::ApprovalCommandKind::AlwaysTrust,
    )
    .expect("always trust");
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved
    );
    assert!(
        !state.control.trust.session_trusted_commands().is_empty(),
        "precondition: AlwaysTrust minted a session key (risk={:?} preview={:?})",
        state.approvals.requests[0].risk,
        state.approvals.requests[0].preview
    );

    let executed =
        crate::approval::handoff::shell_handoff_command_from_request(&state.approvals.requests[0])
            .expect("executable command");
    assert_eq!(
        executed, command,
        "the handoff executes the cmd value, not the displayed object"
    );
    let handoff = ShellHandoffRequest::new(
        executed.clone(),
        format!("$ {executed}"),
        "provider-tool-call",
        "agent",
        "req-s1",
        "run-s1",
        10,
    )
    .expect("handoff");
    let block = CommandBlock {
        id: "cmd-s1".to_string(),
        session_id: "s1-session".to_string(),
        command: executed,
        origin: Default::default(),
        cwd: "/repo".to_string(),
        end_cwd: "/repo".to_string(),
        started_at_ms: 10,
        ended_at_ms: 20,
        duration_ms: 10,
        exit_code: 1,
        status: CommandStatus::Completed,
        output: OutputRefs {
            terminal_output_ref: None,
            terminal_output_bytes: 0,
        },
        shell_environment_generation: None,
        audit_identity: None,
    };
    crate::runtime::evidence_delivery::record_shell_handoff_completion(
        &mut state, &handoff, &block, status,
    );
    let key_survived = !state.control.trust.session_trusted_commands().is_empty();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch("2")],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render retry dispatch");
    assert_eq!(state.approvals.requests.len(), 2);
    (state.approvals.requests[1].status, key_survived)
}

#[test]
fn always_trust_on_a_cmd_shaped_request_does_not_survive_an_uncertain_effect() {
    // A `{"cmd": ...}` control request displays the serialized object on its
    // card while the handoff executes the `cmd` value. Minting the session key
    // from the display preview and matching on it, while the uncertain-effect
    // revocation keys off the executed command, leaves the minted key in place:
    // the next attempt replays on an approval whose effect nobody can account
    // for. Every status that leaves the effect uncertain must ask again.
    for status in [
        "failed",
        "interrupted",
        "timed_out",
        crate::types::SHELL_HANDOFF_UNTRACKED_STATUS,
    ] {
        let (retry, key_survived) = cmd_shape_always_trust_then(status);
        assert!(
            !key_survived,
            "{status}: the key AlwaysTrust minted must be gone once the effect is uncertain"
        );
        assert_eq!(
            retry,
            ApprovalRequestStatus::Pending,
            "{status}: a retry under fresh request identities must raise a card"
        );
    }
}

#[test]
fn always_trust_on_a_cmd_shaped_request_survives_a_known_good_completion() {
    // Positive control: a completion that is known to have run and succeeded
    // keeps the trust, so the fix cannot pass by refusing to mint or by
    // revoking unconditionally.
    let (retry, key_survived) = cmd_shape_always_trust_then("completed");

    assert!(
        key_survived,
        "a clean completion leaves the session key alone"
    );
    assert_eq!(
        retry,
        ApprovalRequestStatus::Approved,
        "the identical cmd-shaped request stays auto-approved"
    );
}

#[test]
fn always_trust_on_a_cmd_shaped_request_covers_only_that_command() {
    // Control on the other axis: the minted key authorizes the executed command
    // it was granted for, not every cmd-shaped request in the session.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        ..InlineState::default()
    };
    let trusted = "touch /tmp/cosh-s1-trusted";
    let other = "touch /tmp/cosh-s1-other";
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command(trusted).expect("trust key"),
    );
    let dispatch = |slot: &str, command: &str| GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-s1b".to_string(),
            request_id: format!("ctrl-s1b-{slot}"),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "cmd": command }),
            tool_use_id: format!("toolu-s1b-{slot}"),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    };
    let mut output = Vec::new();

    // One render call per proposal: an auto-approved request ends the event
    // pass, so batching the two would never reach the second.
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch("1", trusted)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render trusted dispatch");
    crate::agent::events::render_agent_structured_events(
        &mut state,
        &[dispatch("2", other)],
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render other dispatch");

    assert_eq!(state.approvals.requests.len(), 2);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved,
        "the trusted command is auto-approved by its executed bytes"
    );
    assert_eq!(
        state.approvals.requests[1].status,
        ApprovalRequestStatus::Pending,
        "a different command must not ride on that trust"
    );
}

#[test]
fn auto_mode_preloaded_trust_checks_executable_control_input() {
    for (command, expected) in [
        ("reboot", ApprovalRequestStatus::Pending),
        ("sh -c 'echo $(reboot)'", ApprovalRequestStatus::Pending),
        ("echo harmless", ApprovalRequestStatus::Approved),
    ] {
        for input in [
            serde_json::json!({"cmd": command}),
            serde_json::json!({"command": command}),
            serde_json::json!(command),
        ] {
            let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
            let mut state = InlineState {
                approval_mode: CoshApprovalMode::Auto,
                ..InlineState::default()
            };
            state.control.trust.trust_session_command(
                crate::approval::handoff::trust_key_from_command(command).expect("trust key"),
            );
            let event = GovernedEvent {
                decision: GovernanceDecision::Display,
                policy_decision: GovernancePolicyDecision::NeedsUserApproval,
                event: AgentEvent::ToolPermissionRequest {
                    run_id: "risk-control".to_string(),
                    request_id: "risk-request".to_string(),
                    tool_name: "Bash".to_string(),
                    tool_input: input.clone(),
                    tool_use_id: "risk-tool".to_string(),
                    hook_requires_approval: false,
                    audit_ref: None,
                },
                reason: "shell command".to_string(),
                display_text: "shell command".to_string(),
                auto_execute: false,
            };
            crate::agent::events::render_agent_structured_events(
                &mut state,
                &[event],
                None,
                AgentRunOrigin::Standard,
                &mut Vec::new(),
                &adapter,
            )
            .expect("render control request");
            assert_eq!(state.approvals.requests.len(), 1, "{input}");
            assert_eq!(state.approvals.requests[0].status, expected, "{input}");
            assert_eq!(
                state.control.shell_handoff().approved_is_empty(),
                expected == ApprovalRequestStatus::Pending,
                "{input}"
            );
        }
    }
}

#[test]
fn trusted_command_does_not_auto_approve_an_escaped_trailing_space_variant() {
    // The trailing space in `touch /tmp/cosh-e01-esc\ ` is escaped, so bash
    // passes it as part of the filename; collapsing edge whitespace would put
    // it under the key of `touch /tmp/cosh-e01-esc\` and auto-approve a
    // different argument. The authorization key keeps raw bytes, so the
    // variant must ask.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-escaped-space");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("touch /tmp/cosh-e01-esc\\")
            .expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "touch /tmp/cosh-e01-esc\\ " }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render escaped-space approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn trusted_command_does_not_auto_approve_a_cr_suffixed_variant() {
    // Same class through a control byte: CR is not in bash's IFS, so a
    // trailing `\r` is argument data, not ignorable edge whitespace. CR can
    // never reach execution - `ShellHandoffRequest::validate` rejects control
    // characters - so this test pins key distinction and blocking only, and
    // makes no claim about executed bytes.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-cr-suffix");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    state.control.trust.trust_session_command(
        crate::approval::handoff::trust_key_from_command("touch /tmp/cosh-e01-cr")
            .expect("trust key"),
    );
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": "touch /tmp/cosh-e01-cr\r" }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render cr-suffixed approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Pending,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn trusted_escaped_space_command_queues_a_handoff_with_the_same_bytes() {
    // Positive control and same-source check on a command the real handoff path
    // accepts: `ShellHandoffRequest::validate` rejects control characters, so a
    // CR-suffixed command can never be queued or executed and is covered by the
    // key-distinction and block tests only. Trusting these bytes verbatim
    // auto-approves the identical proposal and queues a real handoff, and
    // `emit_next_approved` is the step that hands bytes to the PTY, so what it
    // emits must equal both the proposal and the minted key - authorization and
    // execution drawing from one source, not from two independently normalized
    // strings.
    let command = "touch /tmp/cosh-e01-esc-exact\\ ";
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("e01-esc-exact");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    let key = crate::approval::handoff::trust_key_from_command(command).expect("trust key");
    state.control.trust.trust_session_command(key.clone());
    let governed = [GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: "ctrl-1".to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": command }),
            tool_use_id: "toolu-1".to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render identical escaped-space approval");

    assert_eq!(state.approvals.requests.len(), 1);
    assert_eq!(
        state.approvals.requests[0].status,
        ApprovalRequestStatus::Approved,
        "execution_path={:?}",
        state.approvals.requests[0].execution_path,
    );
    // Drive the real queue: `queue_approved_shell_handoff` parked the request
    // in the approved deque, and `emit_next_approved` is the step that hands
    // those bytes to the PTY. What it emits is what bash will run.
    let emitted = state
        .control
        .shell_handoff_mut()
        .emit_next_approved(0)
        .expect("the approved request was queued and emits to the PTY");
    assert_eq!(
        emitted.command, command,
        "emitted bytes must equal the proposal"
    );
    assert_eq!(
        emitted.command, key,
        "emitted bytes must equal the minted key"
    );
    assert!(state.control.shell_handoff().pending_front().is_some());
}

fn read_audit_segments(root: &std::path::Path) -> String {
    let mut content = String::new();
    let segments = root.join("v1/segments");
    if let Ok(dates) = std::fs::read_dir(&segments) {
        for date in dates.flatten() {
            if let Ok(files) = std::fs::read_dir(date.path()) {
                for file in files.flatten() {
                    if let Ok(text) = std::fs::read_to_string(file.path()) {
                        content.push_str(&text);
                    }
                }
            }
        }
    }
    content
}

fn heredoc_governed_event(command: &str, request_id: &str, tool_use_id: &str) -> GovernedEvent {
    GovernedEvent {
        decision: GovernanceDecision::Display,
        policy_decision: GovernancePolicyDecision::NeedsUserApproval,
        event: AgentEvent::ToolPermissionRequest {
            run_id: "run-1".to_string(),
            request_id: request_id.to_string(),
            tool_name: "Bash".to_string(),
            tool_input: serde_json::json!({ "command": command }),
            tool_use_id: tool_use_id.to_string(),
            hook_requires_approval: false,
            audit_ref: None,
        },
        reason: "shell command".to_string(),
        display_text: "shell command".to_string(),
        auto_execute: false,
    }
}

fn drain_responses(
    rx: &std::sync::mpsc::Receiver<crate::adapter::ApprovalChannelMessage>,
) -> Vec<crate::adapter::ApprovalResponse> {
    rx.try_iter()
        .filter_map(|message| match message {
            crate::adapter::ApprovalChannelMessage::Response(response) => Some(response),
            crate::adapter::ApprovalChannelMessage::Receipt { .. }
            | crate::adapter::ApprovalChannelMessage::EcsTrialControl { .. } => None,
        })
        .collect()
}

#[test]
fn auto_and_trust_heredoc_handoff_block_consistently() {
    // #10316: a bare-newline heredoc fails handoff validation. Auto (exact
    // trust key) and Trust must each persist Blocked everywhere — stored
    // request, journal, audit, provider verdict — never approve-then-flip,
    // never queue, never render "sent to shell", and never hang the turn.
    let command = "cat <<'EOF' | wc -w\nhello world foo\nEOF";
    for mode in [CoshApprovalMode::Auto, CoshApprovalMode::Trust] {
        let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
        let audit_root = unique_audit_root("10316-heredoc");
        let mut state = InlineState {
            approval_mode: mode,
            audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
                audit_root.path(),
            )),
            ..InlineState::default()
        };
        let (active_run, approval_rx) =
            crate::agent::run::test_support::test_active_run_with_id("run-1");
        state.agent_run.active = Some(active_run);
        state
            .control
            .approval_ledger_mut()
            .register("run-1", "ctrl-1");
        if mode == CoshApprovalMode::Auto {
            let key = crate::approval::handoff::trust_key_from_command(command).expect("trust key");
            state.control.trust.trust_session_command(key);
        }
        let governed = [heredoc_governed_event(command, "ctrl-1", "toolu-1")];
        let mut output = Vec::new();

        crate::agent::events::render_agent_structured_events(
            &mut state,
            &governed,
            None,
            AgentRunOrigin::Standard,
            &mut output,
            &adapter,
        )
        .expect("render heredoc approval");

        let stored = state
            .approvals
            .requests
            .iter()
            .find(|request| request.request_id.as_deref() == Some("ctrl-1"))
            .expect("the heredoc request must be recorded");
        assert_eq!(
            stored.status,
            ApprovalRequestStatus::Blocked,
            "mode={mode:?}"
        );
        assert_eq!(
            stored.execution_path,
            Some("blocked_handoff_validation"),
            "mode={mode:?}"
        );

        let journal: Vec<_> = state
            .approvals
            .journal
            .iter()
            .filter(|entry| entry.request_id.as_deref() == Some("ctrl-1"))
            .collect();
        assert_eq!(
            journal.len(),
            1,
            "mode={mode:?}: one terminal journal entry"
        );
        assert_eq!(
            journal[0].decision,
            ApprovalRequestStatus::Blocked,
            "mode={mode:?}"
        );

        assert!(
            state.control.shell_handoff().approved_is_empty(),
            "mode={mode:?}: a blocked command must not queue for the foreground shell"
        );

        let responses = drain_responses(&approval_rx);
        assert_eq!(
            responses.len(),
            1,
            "mode={mode:?}: exactly one terminal verdict: {responses:?}"
        );
        assert_eq!(responses[0].request_id, "ctrl-1", "mode={mode:?}");
        match &responses[0].decision {
            ApprovalDecision::Deny { message } => {
                assert!(
                    message.contains("blocked this Bash tool request"),
                    "mode={mode:?}: {message}"
                );
                assert!(
                    message.contains("Rewrite it as a single line"),
                    "mode={mode:?}: rewrite hint missing: {message}"
                );
            }
            other => panic!("mode={mode:?}: expected Deny, got {other:?}"),
        }

        assert!(
            !state
                .control
                .approval_ledger()
                .unresponded_for_run("run-1")
                .contains(&"ctrl-1".to_string()),
            "mode={mode:?}: the control request ledger must be settled"
        );

        let rendered = String::from_utf8(output).expect("utf8");
        assert!(rendered.contains("Blocked"), "mode={mode:?}: {rendered}");
        assert!(
            !rendered.contains("sent to shell"),
            "mode={mode:?}: a blocked handoff must not render a sent-to-shell receipt: {rendered}"
        );

        let audit_content = read_audit_segments(audit_root.path());
        assert!(audit_content.contains("approval.resolved"), "mode={mode:?}");
        assert!(
            audit_content.contains("denied"),
            "mode={mode:?}: the persisted audit resolution must be denied: {audit_content}"
        );
        assert!(
            !audit_content.contains("allowed"),
            "mode={mode:?}: audit must not record an allowed resolution: {audit_content}"
        );
    }
}

#[test]
fn heredoc_block_does_not_rewrite_a_prior_resolved_staged_decision() {
    // #10316/#2156: control requests may reuse a tool_use_id. A later heredoc
    // block settles only its own entry; it must never rewrite an earlier
    // resolved staged decision that shares the tool_use_id.
    let command = "cat <<'EOF' | wc -w\nhello world foo\nEOF";
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("10316-staged-reuse");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    let (active_run, approval_rx) =
        crate::agent::run::test_support::test_active_run_with_id("run-1");
    state.agent_run.active = Some(active_run);
    state.approvals.journal.push(RuntimeApprovalJournalEntry {
        id: "req-old".to_string(),
        audit_ref: None,
        run_id: "run-1".to_string(),
        source: "approved_provider_shell_tool",
        kind: ApprovalRequestKind::Tool,
        subject: "Bash".to_string(),
        preview: "$ df -h".to_string(),
        preview_hash: "old-hash".to_string(),
        risk: "medium",
        request_id: Some("ctrl-old".to_string()),
        tool_use_id: Some("toolu-shared".to_string()),
        actor: "agent-auto",
        decision: ApprovalRequestStatus::Approved,
        execution_path: Some("staged_resolved_late_verdict"),
        command_block_id: None,
        redaction_status: None,
        assessment: None,
    });
    let key = crate::approval::handoff::trust_key_from_command(command).expect("trust key");
    state.control.trust.trust_session_command(key);
    state
        .control
        .approval_ledger_mut()
        .register("run-1", "ctrl-new");
    let governed = [heredoc_governed_event(command, "ctrl-new", "toolu-shared")];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render reused-toolu heredoc");

    let old = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.request_id.as_deref() == Some("ctrl-old"))
        .expect("prior resolved staged entry");
    assert_eq!(
        old.decision,
        ApprovalRequestStatus::Approved,
        "a later block must not rewrite the prior resolved staged decision"
    );
    assert_eq!(old.execution_path, Some("staged_resolved_late_verdict"));

    let new = state
        .approvals
        .journal
        .iter()
        .find(|entry| entry.request_id.as_deref() == Some("ctrl-new"))
        .expect("the new blocked entry");
    assert_eq!(new.decision, ApprovalRequestStatus::Blocked);
    assert!(state.control.shell_handoff().approved_is_empty());
    let responses = drain_responses(&approval_rx);
    assert_eq!(responses.len(), 1);
    assert_eq!(responses[0].request_id, "ctrl-new");
    assert!(matches!(
        responses[0].decision,
        ApprovalDecision::Deny { .. }
    ));
}

#[test]
fn auto_single_line_handoff_positive_control() {
    // #10316 positive control: a valid single-line command still auto-approves,
    // queues, and emits byte-identical bytes to the foreground shell.
    let command = "echo heredoc-control-10316";
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("10316-control");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    let (active_run, _approval_rx) =
        crate::agent::run::test_support::test_active_run_with_id("run-1");
    state.agent_run.active = Some(active_run);
    let key = crate::approval::handoff::trust_key_from_command(command).expect("trust key");
    state.control.trust.trust_session_command(key);
    let governed = [heredoc_governed_event(command, "ctrl-ok", "toolu-ok")];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render single-line control");

    let stored = state
        .approvals
        .requests
        .iter()
        .find(|request| request.request_id.as_deref() == Some("ctrl-ok"))
        .expect("control request recorded");
    assert_eq!(stored.status, ApprovalRequestStatus::Approved);
    let emitted = state
        .control
        .shell_handoff_mut()
        .emit_next_approved(0)
        .expect("the valid single-line command must queue and emit");
    assert_eq!(emitted.command, command);
    let rendered = String::from_utf8(output).expect("utf8");
    assert!(rendered.contains("sent to shell"), "{rendered}");
}

#[test]
fn blocked_handoff_continues_the_batch_so_later_approvals_are_not_orphaned() {
    // #10316 review: a delivered deny (run continues) must not end the batch.
    // A later high-risk request in the same batch must still reach its normal
    // pending approval card instead of being orphaned into the generic
    // unhomed-control drain.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("10316-batch");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Trust,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    let (active_run, approval_rx) =
        crate::agent::run::test_support::test_active_run_with_id("run-1");
    state.agent_run.active = Some(active_run);
    state
        .control
        .approval_ledger_mut()
        .register("run-1", "ctrl-1");
    state
        .control
        .approval_ledger_mut()
        .register("run-1", "ctrl-2");
    let governed = [
        heredoc_governed_event(
            "cat <<'EOF' | wc -w\nhello world foo\nEOF",
            "ctrl-1",
            "toolu-1",
        ),
        heredoc_governed_event("reboot", "ctrl-2", "toolu-2"),
    ];
    let mut output = Vec::new();

    crate::agent::events::render_agent_structured_events(
        &mut state,
        &governed,
        None,
        AgentRunOrigin::Standard,
        &mut output,
        &adapter,
    )
    .expect("render mixed batch");

    let first = state
        .approvals
        .requests
        .iter()
        .find(|request| request.request_id.as_deref() == Some("ctrl-1"))
        .expect("heredoc request recorded");
    assert_eq!(first.status, ApprovalRequestStatus::Blocked);
    let responses = drain_responses(&approval_rx);
    assert!(
        responses
            .iter()
            .any(|response| response.request_id == "ctrl-1"
                && matches!(response.decision, ApprovalDecision::Deny { .. })),
        "the blocked heredoc must deliver its deny verdict: {responses:?}"
    );

    let second = state
        .approvals
        .requests
        .iter()
        .find(|request| request.request_id.as_deref() == Some("ctrl-2"))
        .expect("the later high-risk request must still be registered, not orphaned");
    assert_eq!(second.status, ApprovalRequestStatus::Pending);
    assert!(state.approvals.active_panel_id.is_some());
    assert!(state.control.shell_handoff().approved_is_empty());
}

#[test]
fn required_audit_authorization_failure_settles_the_journal_to_blocked() {
    // #10316 review: when required audit cannot persist execution authorization
    // after the approval was already journaled Approved, the journal entry this
    // recording appended must be corrected to Blocked so log, request, receipt,
    // and provider verdict agree.
    let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
    let audit_root = unique_audit_root("10316-audit-authz");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    let (active_run, approval_rx) =
        crate::agent::run::test_support::test_active_run_with_id("run-1");
    state.agent_run.active = Some(active_run);
    state
        .control
        .approval_ledger_mut()
        .register("run-1", "ctrl-audit");
    let request = shell_request(
        ProviderShellRequestKind::ControlPermission,
        Some("ctrl-audit"),
        Some("toolu-audit"),
    );
    let (mut request, journal_index) =
        crate::approval::requests::record_auto_approved_request(&mut state, request, true);
    assert_eq!(request.status, ApprovalRequestStatus::Approved);
    assert_eq!(
        state
            .approvals
            .journal
            .get(journal_index)
            .expect("journal entry appended")
            .decision,
        ApprovalRequestStatus::Approved
    );

    // The approval resolution persisted; only execution authorization fails.
    state.audit =
        Some(crate::journal::audit::ShellAuditRecorder::test_required_unavailable("session-1"));
    let mut output = Vec::new();
    let flow = apply_auto_approved_request_outcome(
        &mut state,
        &mut request,
        journal_index,
        MessageId::ApprovalResolutionAutoApprovedTitle,
        &mut output,
    )
    .expect("apply outcome");
    assert_eq!(flow, AutoApprovalFlow::Continue);

    assert_eq!(request.status, ApprovalRequestStatus::Blocked);
    assert_eq!(request.execution_path, Some("blocked_audit_required"));
    assert_eq!(
        state
            .approvals
            .journal
            .get(journal_index)
            .expect("journal entry")
            .decision,
        ApprovalRequestStatus::Blocked,
        "the journal must reflect the final Blocked decision"
    );
    assert_eq!(
        state
            .approvals
            .requests
            .iter()
            .find(|stored| stored.id == request.id)
            .expect("stored request")
            .status,
        ApprovalRequestStatus::Blocked
    );
    let responses = drain_responses(&approval_rx);
    assert!(
        responses
            .iter()
            .any(|response| response.request_id == "ctrl-audit"
                && matches!(response.decision, ApprovalDecision::Deny { .. })),
        "the provider must receive a terminal deny verdict: {responses:?}"
    );
    let rendered = String::from_utf8(output).expect("utf8");
    assert!(rendered.contains("Blocked"), "{rendered}");
    assert!(!rendered.contains("sent to shell"), "{rendered}");
    let _ = adapter;
}

#[test]
fn audit_authorization_failure_does_not_overwrite_a_same_numbered_staged_entry() {
    // #10316 review P1-1: journal ids are display numbers (`req-{n}`) reused by
    // staged entries that never push into `requests`. The authorization-failure
    // write-back must correct only the entry this recording appended (by index),
    // never an unrelated same-numbered staged_unresolved entry.
    let audit_root = unique_audit_root("10316-journal-collision");
    let mut state = InlineState {
        approval_mode: CoshApprovalMode::Auto,
        audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
            audit_root.path(),
        )),
        ..InlineState::default()
    };
    let (active_run, _approval_rx) =
        crate::agent::run::test_support::test_active_run_with_id("run-1");
    state.agent_run.active = Some(active_run);
    state
        .control
        .approval_ledger_mut()
        .register("run-1", "ctrl-audit");

    let staged = RuntimeApprovalRequest {
        run_id: "run-other".to_string(),
        ..shell_request(
            ProviderShellRequestKind::ControlPermission,
            Some("ctrl-staged"),
            Some("toolu-staged"),
        )
    };
    crate::approval::requests::record_staged_unresolved_request(&mut state, staged);
    assert_eq!(state.approvals.journal[0].id, "req-1");
    assert_eq!(
        state.approvals.journal[0].execution_path,
        Some("staged_unresolved")
    );

    let request = shell_request(
        ProviderShellRequestKind::ControlPermission,
        Some("ctrl-audit"),
        Some("toolu-audit"),
    );
    let (mut request, journal_index) =
        crate::approval::requests::record_auto_approved_request(&mut state, request, true);
    assert_eq!(request.id, "req-1");
    assert_eq!(journal_index, 1);
    assert_eq!(state.approvals.journal[1].id, "req-1");

    state.audit =
        Some(crate::journal::audit::ShellAuditRecorder::test_required_unavailable("session-1"));
    let mut output = Vec::new();
    apply_auto_approved_request_outcome(
        &mut state,
        &mut request,
        journal_index,
        MessageId::ApprovalResolutionAutoApprovedTitle,
        &mut output,
    )
    .expect("apply outcome");

    assert_eq!(
        state.approvals.journal[1].decision,
        ApprovalRequestStatus::Blocked
    );
    assert_eq!(
        state.approvals.journal[1].execution_path,
        Some("blocked_audit_required")
    );
    assert_eq!(
        state.approvals.journal[0].execution_path,
        Some("staged_unresolved"),
        "the unrelated same-numbered staged entry must keep its marker"
    );
    assert_eq!(state.approvals.journal[0].run_id, "run-other");
}

#[test]
fn configured_blank_commands_do_not_auto_approve_invalid_handoffs() {
    for command in [" ", "\t\n", "\r\u{000b}\u{000c}", "\u{00a0}"] {
        let mut config = crate::config::CoshConfig::default();
        config.approval_mode = CoshApprovalMode::Auto;
        config.trusted_commands.push(command.to_string());
        let audit_root = unique_audit_root("blank-config-key");
        let mut state = InlineState {
            approval_mode: config.approval_mode,
            audit: Some(crate::journal::audit::ShellAuditRecorder::test_with_root(
                audit_root.path(),
            )),
            ..InlineState::default()
        };
        for configured in &config.trusted_commands {
            if let Some(key) = crate::approval::handoff::trust_key_from_command(configured) {
                state.control.trust.trust_session_command(key);
            }
        }
        let governed = [GovernedEvent {
            decision: GovernanceDecision::Display,
            policy_decision: GovernancePolicyDecision::NeedsUserApproval,
            event: AgentEvent::ToolPermissionRequest {
                run_id: "run-1".to_string(),
                request_id: "ctrl-blank".to_string(),
                tool_name: "Bash".to_string(),
                tool_input: serde_json::json!({ "command": command }),
                tool_use_id: "toolu-blank".to_string(),
                hook_requires_approval: false,
                audit_ref: None,
            },
            reason: "shell command".to_string(),
            display_text: "shell command".to_string(),
            auto_execute: false,
        }];
        let adapter = AdapterInstance::QwenCli(QwenCliAdapter::default());
        let mut output = Vec::new();
        crate::agent::events::render_agent_structured_events(
            &mut state,
            &governed,
            None,
            AgentRunOrigin::Standard,
            &mut output,
            &adapter,
        )
        .expect("render configured blank command");
        assert_eq!(state.approvals.requests.len(), 1);
        assert_eq!(
            state.approvals.requests[0].status,
            ApprovalRequestStatus::Pending,
            "{command:?}"
        );
        assert!(state.approvals.active_panel_id.is_some());
        assert!(state.control.trust.session_trusted_commands().is_empty());
        assert!(state.control.shell_handoff().approved_is_empty());
        assert!(state.control.shell_handoff().pending_front().is_none());
    }
}
