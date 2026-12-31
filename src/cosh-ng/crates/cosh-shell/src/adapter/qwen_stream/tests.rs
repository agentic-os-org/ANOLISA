use super::*;
use crate::types::EcsTrialProgress;

fn parser() -> QwenStreamParser {
    QwenStreamParser::new("test-run".to_string(), None)
}

#[test]
fn text_delta_from_stream_event() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hello"}}}"#);
    assert_eq!(events.len(), 1);
    assert!(matches!(&events[0], AgentEvent::TextDelta { text, .. } if text == "hello"));
}

#[test]
fn system_init_extracts_model() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"system","subtype":"init","session_id":"sess-1","model":"qwen3.7-max","tools":[],"copilot_version":"2.4.1"}"#);
    assert_eq!(events.len(), 1);
    assert!(
        matches!(&events[0], AgentEvent::StatusChanged { phase, message, .. }
        if phase == "initialized" && message.contains("qwen3.7-max") && !message.contains("claude"))
    );
}

#[test]
fn result_success() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"result","subtype":"success","session_id":"s","is_error":false,"result":"done","duration_ms":100}"#);
    assert!(events
        .iter()
        .any(|e| matches!(e, AgentEvent::TextDelta { text, .. } if text == "done")));
    assert!(events.iter().any(|e| matches!(e, AgentEvent::AgentCompleted { summary, .. } if summary == "analysis completed")));
}

#[test]
fn result_error() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"result","is_error":true,"errors":["rate limit"]}"#);
    assert!(events.iter().any(
        |e| matches!(e, AgentEvent::AgentFailed { error, .. } if error.contains("rate limit"))
    ));
}

#[test]
fn thinking_delta() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"hmm"}}}"#);
    assert_eq!(events.len(), 1);
    assert!(
        matches!(&events[0], AgentEvent::StatusChanged { phase, message, .. }
        if phase == "thinking" && message == "thinking")
    );
}

#[test]
fn localizes_capitalized_claude_wording() {
    let mut p = parser();
    let events = p.localize_event(AgentEvent::StatusChanged {
        run_id: "r".to_string(),
        phase: "starting".to_string(),
        message: "Starting Claude Code backend".to_string(),
    });
    assert!(
        matches!(&events[..], [AgentEvent::StatusChanged { message, .. }]
        if message == "Starting model backend")
    );
}

#[test]
fn session_id_remembered() {
    let state = Arc::new(Mutex::new(None::<String>));
    let mut p = QwenStreamParser::new("r".to_string(), Some(Arc::clone(&state)));
    p.parse_line(r#"{"type":"system","subtype":"init","session_id":"qwen-sess-42","model":"m"}"#);
    assert_eq!(*state.lock().unwrap(), Some("qwen-sess-42".to_string()));
}

#[test]
fn finish_emits_completed_when_no_result() {
    let mut p = parser();
    p.parse_line(r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"hi"}}}"#);
    let mut events = Vec::new();
    p.finish(&mut |e| {
        events.push(e);
        Ok(())
    })
    .unwrap();
    assert!(events.iter().any(|e| matches!(e, AgentEvent::AgentCompleted { summary, .. } if summary == "analysis completed")));
}

#[test]
fn tool_call_from_assistant_snapshot() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"assistant","session_id":"s","message":{"id":"m1","type":"message","role":"assistant","model":"qwen","content":[{"type":"tool_use","id":"call_abc","name":"run_shell_command","input":{"command":"ls -la"}}]}}"#);
    assert!(events
        .iter()
        .any(|e| matches!(e, AgentEvent::ToolCall { name, input, .. }
        if name == "run_shell_command" && input == "ls -la")));
    assert!(events.iter().any(|e| matches!(
        e,
        AgentEvent::ToolCall {
            tool_id: Some(tool_id),
            ..
        } if tool_id == "call_abc"
    )));
}

#[test]
fn tool_result_from_user_snapshot() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"call_abc","is_error":false,"content":"cosh-control-protocol"}]}}"#);
    assert!(matches!(
        &events[..],
        [
            AgentEvent::ToolOutputDelta {
                tool_id,
                stream,
                text,
                ..
            },
            AgentEvent::ToolCompleted {
                tool_id: completed_id,
                status,
                ..
            }
        ] if tool_id == "call_abc"
            && completed_id == "call_abc"
            && stream == "stdout"
            && text == "cosh-control-protocol"
            && status == "success"
    ));
}

#[test]
fn function_call_from_qwen_message_parts() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"assistant","message":{"role":"model","parts":[{"functionCall":{"id":"call_qwen","name":"run_shell_command","args":{"command":"memory_pressure","description":"Check memory","is_background":false}}}]}}"#);
    assert!(matches!(
        &events[..],
        [AgentEvent::ToolCall {
            tool_id: Some(tool_id),
            name,
            input,
            ..
        }] if tool_id == "call_qwen" && name == "run_shell_command" && input == "memory_pressure"
    ));
}

#[test]
fn function_response_from_qwen_message_parts_uses_result_display() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"tool_result","message":{"role":"user","parts":[{"functionResponse":{"id":"call_qwen","name":"run_shell_command","response":{"output":"Command: memory_pressure\nOutput: wrapped output"}}}]},"toolCallResult":{"callId":"call_qwen","status":"success","resultDisplay":"System-wide memory free percentage: 87%"}}"#);
    assert!(matches!(
        &events[..],
        [
            AgentEvent::ToolOutputDelta {
                tool_id,
                stream,
                text,
                ..
            },
            AgentEvent::ToolCompleted {
                tool_id: completed_id,
                status,
                ..
            }
        ] if tool_id == "call_qwen"
            && completed_id == "call_qwen"
            && stream == "stdout"
            && text == "System-wide memory free percentage: 87%"
            && status == "success"
    ));
}

#[test]
fn error_tool_result_from_user_snapshot() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"user","message":{"content":[{"type":"tool_result","tool_use_id":"call_err","is_error":true,"content":"permission denied"}]}}"#);
    assert!(matches!(
        &events[..],
        [
            AgentEvent::ToolOutputDelta {
                tool_id,
                stream,
                text,
                ..
            },
            AgentEvent::ToolCompleted {
                tool_id: completed_id,
                status,
                ..
            }
        ] if tool_id == "call_err"
            && completed_id == "call_err"
            && stream == "stderr"
            && text == "permission denied"
            && status == "error"
    ));
}

#[test]
fn question_from_assistant_snapshot() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"assistant","session_id":"s","message":{"id":"m1","type":"message","role":"assistant","model":"qwen","content":[{"type":"tool_use","id":"call_question","name":"AskUserQuestion","input":{"questions":[{"question":"Pick a shell","header":"Shell","options":[{"label":"bash"},{"label":"zsh"}],"multiSelect":false,"allowFreeText":false}]}}]}}"#);
    assert!(
        events.iter().any(|e| matches!(
            e,
            AgentEvent::UserQuestion {
                question,
                options,
                allow_free_text,
                ..
            } if question == "Pick a shell" && options == &vec!["bash".to_string(), "zsh".to_string()] && !allow_free_text
        )),
        "expected UserQuestion, got: {events:?}"
    );
}

#[test]
fn multi_select_question_from_permission_request() {
    let mut p = parser();
    let events = p.parse_line(r#"{"event":"permission_request","toolName":"AskUserQuestion","input":{"questions":[{"question":"Choose checks","header":"Checks","options":[{"label":"Lint"},{"label":"Unit tests"}],"multiSelect":true,"allowFreeText":true}]},"permissionLevel":null}"#);
    assert!(events.iter().any(|e| matches!(
        e,
        AgentEvent::UserQuestion {
            question,
            options,
            allow_free_text,
            ..
        } if question == "Choose checks" && options == &vec!["Lint".to_string(), "Unit tests".to_string()] && *allow_free_text
    )));
}

#[test]
fn free_text_only_question_from_assistant_snapshot() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"assistant","session_id":"s","message":{"id":"m1","type":"message","role":"assistant","model":"qwen","content":[{"type":"tool_use","id":"call_question","name":"AskUserQuestion","input":{"question":"Describe the project goal","allowFreeText":true}}]}}"#);
    assert!(
        events.iter().any(|e| matches!(
            e,
            AgentEvent::UserQuestion {
                question,
                options,
                allow_free_text,
                ..
            } if question == "Describe the project goal" && options.is_empty() && *allow_free_text
        )),
        "expected free-text UserQuestion, got: {events:?}"
    );
}

#[test]
fn synthetic_question_from_text_fallback() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"assistant","session_id":"s","message":{"id":"m1","type":"message","role":"assistant","model":"qwen","content":[{"type":"text","text":"COSH_QUESTION: {\"question\":\"你喜欢什么颜色？\",\"options\":[],\"allow_free_text\":true,\"multi_select\":false}"}]}}"#);
    assert!(
        events.iter().any(|e| matches!(
            e,
            AgentEvent::UserQuestion {
                question,
                options,
                allow_free_text,
                selection_mode,
                ..
            } if question == "你喜欢什么颜色？"
                && options.is_empty()
                && *allow_free_text
                && *selection_mode == crate::types::QuestionSelectionMode::Single
        )),
        "expected synthetic UserQuestion, got: {events:?}"
    );
}

#[test]
fn synthetic_question_from_multiline_text_fallback() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"assistant","session_id":"s","message":{"id":"m1","type":"message","role":"assistant","model":"qwen","content":[{"type":"text","text":"COSH_QUESTION: {\n  \"question\":\"检索什么？\",\n  \"options\":[\"文件\",\"进程\"],\n  \"allow_free_text\":true,\n  \"multi_select\":false\n}"}]}}"#);
    assert!(events.iter().any(|e| matches!(
        e,
        AgentEvent::UserQuestion {
            question,
            options,
            allow_free_text,
            ..
        } if question == "检索什么？"
            && options == &vec!["文件".to_string(), "进程".to_string()]
            && *allow_free_text
    )));
}

#[test]
fn synthetic_question_from_split_text_delta() {
    let mut p = parser();
    let first = p.parse_line(r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"COSH_QUESTION: {\"question\":\"检索什么？\""}}}"#);
    assert!(first.is_empty(), "marker should be buffered: {first:?}");
    let second = p.parse_line(r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":",\"options\":[\"文件\"],\"allow_free_text\":true,\"multi_select\":false}"}}}"#);
    assert!(second.iter().any(|e| matches!(
        e,
        AgentEvent::UserQuestion {
            question,
            options,
            allow_free_text,
            ..
        } if question == "检索什么？"
            && options == &vec!["文件".to_string()]
            && *allow_free_text
    )));
}

#[test]
fn synthetic_question_marker_can_span_text_delta_boundary() {
    let mut p = parser();
    let first = p.parse_line(r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"COSH_QUES"}}}"#);
    assert!(
        first.is_empty(),
        "partial marker should be buffered: {first:?}"
    );
    let second = p.parse_line(r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"TION: {\"question\":\"Project nickname?\",\"options\":[],\"allow_free_text\":true,\"multi_select\":false}"}}}"#);
    assert!(second.iter().any(|e| matches!(
        e,
        AgentEvent::UserQuestion {
            question,
            options,
            allow_free_text,
            ..
        } if question == "Project nickname?" && options.is_empty() && *allow_free_text
    )));
}

#[test]
fn extra_co_fields_ignored() {
    let mut p = parser();
    let events = p.parse_line(r#"{"type":"stream_event","uuid":"xxx","parent_tool_use_id":"yyy","message_id":"zzz","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"ok"}}}"#);
    assert_eq!(events.len(), 1);
    assert!(matches!(&events[0], AgentEvent::TextDelta { text, .. } if text == "ok"));
}

#[test]
fn flushes_pending_marker_prefix_on_result_finish_and_tool_call() {
    // 1. Single-shot result ending in "C" (prefix of "COSH_QUESTION:").
    let mut p = parser();
    let mut events = p.parse_line(
        r#"{"type":"result","subtype":"success","session_id":"s","is_error":false,"result":"Recommended language: C","duration_ms":100}"#,
    );
    p.finish(&mut |e| {
        events.push(e);
        Ok(())
    })
    .unwrap();
    let text: String = events
        .iter()
        .filter_map(|e| match e {
            AgentEvent::TextDelta { text, .. } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    assert_eq!(text, "Recommended language: C");
    assert!(matches!(
        events.last(),
        Some(AgentEvent::AgentCompleted { .. })
    ));

    // 2. Streamed text delta ending in "COSH" finalized via finish().
    let mut p2 = parser();
    let mut events2 = p2.parse_line(
        r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Mode: COSH"}}}"#,
    );
    p2.finish(&mut |e| {
        events2.push(e);
        Ok(())
    })
    .unwrap();
    let text2: String = events2
        .iter()
        .filter_map(|e| match e {
            AgentEvent::TextDelta { text, .. } => Some(text.as_str()),
            _ => None,
        })
        .collect();
    assert_eq!(text2, "Mode: COSH");
    assert!(matches!(
        events2.last(),
        Some(AgentEvent::AgentCompleted { .. })
    ));

    // 3. Streamed text delta ending in "COSH" before a ToolCall flushes before the tool call.
    let mut p3 = parser();
    let pre = p3.parse_line(
        r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Check COSH"}}}"#,
    );
    assert!(matches!(&pre[..], [AgentEvent::TextDelta { text, .. }] if text == "Check "));
    let on_tool = p3.parse_line(
        r#"{"type":"assistant","session_id":"s","message":{"id":"m1","type":"message","role":"assistant","model":"qwen","content":[{"type":"tool_use","id":"call_1","name":"run_shell_command","input":{"command":"pwd"}}]}}"#,
    );
    assert!(
        matches!(
            &on_tool[..],
            [
                AgentEvent::TextDelta { text, .. },
                AgentEvent::ToolCall { name, .. }
            ] if text == "COSH" && name == "run_shell_command"
        ),
        "expected buffered prefix flushed before ToolCall, got: {on_tool:?}"
    );
}

#[test]
fn flushes_pending_marker_prefix_before_agent_failed() {
    // 1. Streamed text ending in a marker prefix followed by an error result.
    let mut p = parser();
    let pre = p.parse_line(
        r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"Fatal in C"}}}"#,
    );
    assert!(matches!(&pre[..], [AgentEvent::TextDelta { text, .. }] if text == "Fatal in "));
    let on_err =
        p.parse_line(r#"{"type":"result","is_error":true,"errors":["Claude Code backend error"]}"#);
    assert!(
        matches!(
            &on_err[..],
            [
                AgentEvent::TextDelta { text, .. },
                AgentEvent::AgentFailed { error, .. }
            ] if text == "C" && error.contains("model backend error")
        ),
        "expected buffered prefix flushed before AgentFailed, got: {on_err:?}"
    );

    // 2. Direct localize_event path with AgentFailed.
    let mut p2 = parser();
    let pre2 = p2.localize_event(AgentEvent::TextDelta {
        run_id: "r".to_string(),
        text: "Mode: COSH".to_string(),
    });
    assert!(matches!(&pre2[..], [AgentEvent::TextDelta { text, .. }] if text == "Mode: "));
    let failed = p2.localize_event(AgentEvent::AgentFailed {
        run_id: "r".to_string(),
        error: "Claude timeout".to_string(),
        error_code: None,
        max_turns: None,
    });
    assert!(
        matches!(
            &failed[..],
            [
                AgentEvent::TextDelta { text, .. },
                AgentEvent::AgentFailed { error, .. }
            ] if text == "COSH" && error == "model timeout"
        ),
        "expected buffered prefix flushed before localized AgentFailed, got: {failed:?}"
    );
}

#[test]
fn split_marker_survives_intervening_status_and_ecs_trial_events() {
    let mut p = parser();
    let first = p.parse_line(
        r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"COSH_QUES"}}}"#,
    );
    assert!(
        first.is_empty(),
        "partial marker should remain buffered: {first:?}"
    );

    let status_from_stream = p.parse_line(
        r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"thinking_delta","thinking":"checking"}}}"#,
    );
    assert!(
        matches!(&status_from_stream[..], [AgentEvent::StatusChanged { phase, .. }] if phase == "thinking"),
        "StatusChanged must not flush partial marker prefix: {status_from_stream:?}"
    );

    let ecs_trial = p.localize_event(AgentEvent::EcsTrialState {
        run_id: "test-run".to_string(),
        progress: EcsTrialProgress {
            run_id: "test-run".to_string(),
            flow_id: "flow-1".to_string(),
            revision: 1,
            phase: "running".to_string(),
            code: None,
            dispatch_state: "active".to_string(),
            local_terminated: false,
            resume_allowed: false,
        },
    });
    assert!(
        matches!(&ecs_trial[..], [AgentEvent::EcsTrialState { .. }]),
        "EcsTrialState must not flush partial marker prefix: {ecs_trial:?}"
    );

    let second = p.parse_line(
        r#"{"type":"stream_event","event":{"type":"content_block_delta","index":0,"delta":{"type":"text_delta","text":"TION: {\"question\":\"Continue?\",\"options\":[\"Yes\",\"No\"],\"allow_free_text\":false,\"multi_select\":false}"}}}"#,
    );
    assert!(
        matches!(
            &second[..],
            [AgentEvent::UserQuestion {
                question,
                options,
                allow_free_text,
                ..
            }] if question == "Continue?"
                && options == &vec!["Yes".to_string(), "No".to_string()]
                && !allow_free_text
        ),
        "split marker should still parse as UserQuestion after StatusChanged/EcsTrialState, got: {second:?}"
    );
}
