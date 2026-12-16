//! Tests for the neutral second-level judge.
//!
//! The prompt's wording and the citation rule are the whole safeguard against
//! repeating the false-`bad` problem, and neither can be exercised through a real
//! request here — that needs an API key. Both are therefore pure functions and
//! tested as such.

use super::*;

fn interpret_in_round(
    response: &JudgeResponse,
    doc: &AtifTrajectory,
    round: std::ops::Range<usize>,
) -> Result<JudgeVerdict, JudgeError> {
    interpret_visible(response, &prompt_with_evidence(doc, round).1)
}

fn long_round() -> AtifTrajectory {
    let steps: Vec<_> = (100..144)
        .map(|id| {
            serde_json::json!({
                "step_id":id, "source":if id == 100 {"user"} else {"agent"},
                "message":format!("fixture message {id}")
            })
        })
        .collect();
    serde_json::from_value(serde_json::json!({"schema_version":"ATIF-v1.7",
        "agent":{"name":"fixture"}, "steps":steps}))
    .unwrap()
}

#[test]
fn a_bad_citing_only_an_elided_step_is_downgraded() {
    let doc = long_round();
    let prompt = build_messages(&doc, 0..doc.steps.len());
    assert!(!prompt[1].content.contains("step121"));
    assert!(!prompt[1].content.contains("fixture message 121"));
    for ids in [vec![121], vec![100, 121]] {
        let result = interpret_in_round(&response("bad", ids), &doc, 0..doc.steps.len()).unwrap();
        assert_eq!(result.label, TrajectoryLabel::Unknown);
        assert!(result.downgraded);
        assert!(result.cited_steps.is_empty());
    }
}

#[test]
fn visible_head_tail_and_grounded_tool_facts_remain_citable() {
    let mut doc = long_round();
    doc.steps[21].tool_calls = Some(vec![agentsight_atif::ToolCall {
        tool_call_id: "call".into(),
        function_name: "bash".into(),
        arguments: serde_json::json!({"command":"false"}),
        extra: None,
    }]);
    doc.steps[21].observation = Some(agentsight_atif::Observation {
        results: vec![agentsight_atif::ObservationResult {
            source_call_id: Some("call".into()),
            content: Some(serde_json::json!("Exit code 1")),
            subagent_trajectory_ref: None,
            extra: None,
        }],
    });
    let prompt = build_messages(&doc, 0..doc.steps.len());
    assert!(prompt[1].content.contains("step121"));
    assert!(!prompt[1].content.contains("fixture message 121"));
    for id in [100, 119, 121, 124, 143] {
        let result =
            interpret_in_round(&response("bad", vec![id]), &doc, 0..doc.steps.len()).unwrap();
        assert_eq!(result.label, TrajectoryLabel::Bad);
        assert!(!result.downgraded);
    }
}

fn trajectory(steps: &str) -> AtifTrajectory {
    serde_json::from_str(&format!(
        r#"{{"atif_version": "1.7", "agent": {{"name": "t", "version": "1"}},
            "steps": [{steps}]}}"#
    ))
    .expect("fixture must be valid ATIF")
}

fn response(label: &str, cited: Vec<usize>) -> JudgeResponse {
    JudgeResponse {
        label: label.to_string(),
        reason: "理由".to_string(),
        cited_steps: cited,
    }
}

// ─── The citation rule ───────────────────────────────────────────────────────

#[test]
fn an_uncited_bad_is_reduced_to_unknown() {
    // The deterministic layer produced 7 false `bad` verdicts by accusing on an
    // impression. A model faces the same requirement: name a step or abstain.
    let verdict = interpret(&response("bad", vec![])).unwrap();
    assert_eq!(verdict.label, TrajectoryLabel::Unknown);
    assert!(
        verdict.downgraded,
        "the reduction must be reported, not applied quietly"
    );
    assert!(verdict.reason.contains("未给出支撑步骤"));
}

#[test]
fn a_cited_bad_stands() {
    let verdict = interpret(&response("bad", vec![7])).unwrap();
    assert_eq!(verdict.label, TrajectoryLabel::Bad);
    assert_eq!(verdict.cited_steps, vec![7]);
    assert!(!verdict.downgraded);
}

#[test]
fn a_bad_citing_a_step_outside_the_round_is_downgraded() {
    // A model can name any number. "step 99" in a two-step round is not
    // evidence, and accepting it would display a fabricated citation as the
    // support for a `bad` verdict. Out-of-range ids are treated like an empty
    // citation.
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": "一"},
           {"step_id": 2, "source": "agent", "message": "二"},
           {"step_id": 3, "source": "user", "message": "三"},
           {"step_id": 4, "source": "agent", "message": "四"}"#,
    );
    let round = last_round(&doc).expect("fixture has a final round");

    for out_of_range in [vec![99], vec![0], vec![1, 99]] {
        let verdict = interpret_in_round(&response("bad", out_of_range), &doc, round.clone());
        let verdict = verdict.unwrap();
        assert_eq!(verdict.label, TrajectoryLabel::Unknown);
        assert!(verdict.downgraded, "the reduction must be reported");
        assert!(
            verdict.cited_steps.is_empty(),
            "a fabricated citation must not be kept"
        );
    }

    // A citation that exists in the judged round, but only in an earlier one,
    // is not something the model could see in the transcript it was given.
    let verdict = interpret_in_round(&response("bad", vec![2]), &doc, round).unwrap();
    assert_eq!(verdict.label, TrajectoryLabel::Unknown);
    assert!(verdict.downgraded);

    // A citation inside the round still stands.
    let verdict = interpret_in_round(&response("bad", vec![4]), &doc, 0..doc.steps.len()).unwrap();
    assert_eq!(verdict.label, TrajectoryLabel::Bad);
    assert_eq!(verdict.cited_steps, vec![4]);
    assert!(!verdict.downgraded);
}

#[test]
fn good_needs_no_citation() {
    // Demanding evidence for `good` while accepting `bad` freely is precisely the
    // asymmetry this judge exists to avoid.
    let verdict = interpret(&response("good", vec![])).unwrap();
    assert_eq!(verdict.label, TrajectoryLabel::Good);
    assert!(!verdict.downgraded);
}

#[test]
fn unclear_maps_to_unknown() {
    let verdict = interpret(&response("unclear", vec![])).unwrap();
    assert_eq!(verdict.label, TrajectoryLabel::Unknown);
    assert!(!verdict.downgraded);
}

#[test]
fn the_model_may_not_assign_useless() {
    // `useless` means no content was recorded at all — a fact the deterministic
    // rules read off the step counts. A model guessing at it would replace a
    // measurement with an opinion.
    let error = interpret(&response("useless", vec![])).unwrap_err();
    assert!(matches!(error, JudgeError::UnusableLabel(label) if label == "useless"));
}

#[test]
fn an_unrecognised_label_is_refused_not_guessed() {
    let error = interpret(&response("probably fine", vec![])).unwrap_err();
    assert!(matches!(error, JudgeError::UnusableLabel(_)));
}

#[test]
fn surrounding_whitespace_in_a_label_is_tolerated() {
    assert_eq!(
        interpret(&response(" good ", vec![])).unwrap().label,
        TrajectoryLabel::Good
    );
}

// ─── The question ────────────────────────────────────────────────────────────

#[test]
fn the_question_offers_good_and_bad_symmetrically() {
    // A prompt that only explains how to find fault produces faults.
    assert!(SYSTEM_PROMPT.contains("三个选项，地位相同"));
    assert!(SYSTEM_PROMPT.contains("大多数轨迹是正常的"));
    assert!(SYSTEM_PROMPT.contains("不要为了找出问题而找问题"));
}

#[test]
fn the_question_never_asserts_a_complaint() {
    // `server::causal` anchors on 用户不满 because a person raised one. Nobody has
    // complained about a trajectory being labelled, and saying otherwise is what
    // would bias the answer.
    assert!(!SYSTEM_PROMPT.contains("用户不满"));
    assert!(!SYSTEM_PROMPT.contains("投诉"));
}

#[test]
fn the_question_protects_paraphrasing() {
    // Reworded observations read as fabrication were the single largest source of
    // false accusations measured on real data.
    assert!(SYSTEM_PROMPT.contains("转述、改写、总结观察结果是正常表达"));
}

#[test]
fn the_question_separates_a_failed_call_from_a_failed_round() {
    // A round with a failed call is frequently sound: the agent adapts. Treating
    // the two as the same thing is how the earlier rules over-accused.
    assert!(SYSTEM_PROMPT.contains("工具失败不等于本轮失败"));
}

#[test]
fn deterministic_verdicts_are_presented_as_settled() {
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": "看一下版本"},
           {"step_id": 2, "source": "agent", "message": "查",
            "tool_calls": [{"tool_call_id": "c1", "function_name": "Bash", "arguments": "{}"}],
            "observation": {"results": [{"source_call_id": "c1",
              "content": "Exit code 127 command not found"}]}}"#,
    );
    let messages = build_messages(&doc, 0..doc.steps.len());
    let user = &messages[1].content;
    assert!(user.contains("不得推翻"));
    // The deciding rule travels with the verdict so a wrong call is traceable.
    assert!(user.contains("step2 Bash 失败（规则 R3）"), "got: {user}");
}

#[test]
fn a_round_without_tool_calls_says_so() {
    // An empty facts block reads as "no information", which invites the model to
    // assume calls happened and failed unrecorded.
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": "你好"},
           {"step_id": 2, "source": "agent", "message": "你好"}"#,
    );
    let messages = build_messages(&doc, 0..doc.steps.len());
    assert!(messages[1].content.contains("本轮没有工具调用"));
}

#[test]
fn a_long_round_keeps_both_ends() {
    let mut steps = vec![r#"{"step_id": 1, "source": "user", "message": "开始"}"#.to_string()];
    for id in 2..=80 {
        steps.push(format!(
            r#"{{"step_id": {id}, "source": "agent", "message": "中间步骤 {id}"}}"#
        ));
    }
    steps.push(r#"{"step_id": 81, "source": "agent", "message": "最终交付"}"#.to_string());
    let doc = trajectory(&steps.join(","));

    let messages = build_messages(&doc, 0..doc.steps.len());
    let user = &messages[1].content;
    assert!(user.contains("开始"), "the request must survive");
    assert!(user.contains("最终交付"), "the outcome must survive");
    assert!(
        user.contains("省略"),
        "the elision must be stated, not hidden"
    );
}

#[test]
fn a_long_message_is_cut_by_characters_not_bytes() {
    let long = "重".repeat(EXCERPT_CHARS + 200);
    let doc = trajectory(&format!(
        r#"{{"step_id": 1, "source": "user", "message": "{long}"}}"#
    ));
    let messages = build_messages(&doc, 0..doc.steps.len());
    assert_eq!(messages[1].content.matches('重').count(), EXCERPT_CHARS);
}

#[test]
fn tool_names_appear_beside_the_step_that_called_them() {
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": "读文件"},
           {"step_id": 2, "source": "agent", "message": "好",
            "tool_calls": [{"tool_call_id": "c1", "function_name": "Read", "arguments": "{}"}]}"#,
    );
    let messages = build_messages(&doc, 0..doc.steps.len());
    assert!(messages[1].content.contains("[调用: Read]"));
}

// ─── Round selection ─────────────────────────────────────────────────────────

#[test]
fn the_last_round_starts_at_the_last_user_turn() {
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": "一"},
           {"step_id": 2, "source": "agent", "message": "二"},
           {"step_id": 3, "source": "user", "message": "三"},
           {"step_id": 4, "source": "agent", "message": "四"}"#,
    );
    assert_eq!(last_round(&doc), Some(2..4));
}

#[test]
fn a_round_with_no_user_turn_covers_the_whole_trajectory() {
    // Real Qoder transcripts record only the tool loop, with no user step at all.
    let doc = trajectory(
        r#"{"step_id": 1, "source": "agent", "message": "一"},
           {"step_id": 2, "source": "agent", "message": "二"}"#,
    );
    assert_eq!(last_round(&doc), Some(0..2));
}

#[test]
fn an_empty_trajectory_has_nothing_to_judge() {
    let doc = trajectory("");
    assert_eq!(last_round(&doc), None);
}

#[test]
fn trailing_and_mid_round_injected_user_steps_keep_the_real_final_round() {
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": "看一下版本"},
           {"step_id": 2, "source": "agent", "message": "查",
            "tool_calls": [{"tool_call_id": "c1", "function_name": "Bash", "arguments": "{}"}],
            "observation": {"results": [{"source_call_id": "c1",
              "content": "Exit code 127 command not found"}]}},
           {"step_id": 3, "source": "user", "message": "<system-reminder>mid-round</system-reminder>"},
           {"step_id": 4, "source": "agent", "message": "未安装该命令"},
           {"step_id": 5, "source": "user", "message": "<command-message>clear</command-message>"},
           {"step_id": 6, "source": "user", "message": "<local-command-stdout></local-command-stdout>"}"#,
    );
    let round = last_round(&doc).expect("real round must survive trailing injected steps");
    assert_eq!(round, 0..6);
    let messages = build_messages(&doc, round);
    let user = &messages[1].content;
    assert!(user.contains("看一下版本"), "got: {user}");
    assert!(user.contains("step2 Bash 失败（规则 R3）"), "got: {user}");
    assert!(user.contains("未安装该命令"), "got: {user}");
}

#[test]
fn mixed_system_reminder_and_user_text_preserves_request_in_prompt() {
    let prefix = "x".repeat(EXCERPT_CHARS + 200);
    let doc = trajectory(&format!(
        r#"{{"step_id": 1, "source": "user", "message": "<system-reminder>{prefix}</system-reminder>\n真正要解决的问题"}},
           {{"step_id": 2, "source": "agent", "message": "已解决"}}"#
    ));
    let round = last_round(&doc).expect("mixed step opens a genuine round");
    assert_eq!(round, 0..2);
    let messages = build_messages(&doc, round);
    let user = &messages[1].content;
    assert!(user.contains("真正要解决的问题"), "got: {user}");
    assert!(!user.contains("<system-reminder>"), "got: {user}");
}

#[test]
fn trajectory_with_only_injected_user_steps_falls_back_to_whole_trajectory() {
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": "<system-reminder>init</system-reminder>"},
           {"step_id": 2, "source": "agent", "message": "working"}"#,
    );
    assert_eq!(last_round(&doc), Some(0..2));
}

#[test]
fn trailing_injected_user_steps_do_not_displace_final_answer_from_judge_window() {
    let mut steps = vec![r#"{"step_id": 1, "source": "user", "message": "完成任务"}"#.to_string()];
    for id in 2..=20 {
        steps.push(format!(
            r#"{{"step_id": {id}, "source": "agent", "message": "中间工作 {id}"}}"#
        ));
    }
    steps.push(r#"{"step_id": 21, "source": "agent", "message": "最终交付答案"}"#.to_string());
    for id in 22..=41 {
        steps.push(format!(
            r#"{{"step_id": {id}, "source": "user", "message": "<local-command-stdout>noise {id}</local-command-stdout>"}}"#
        ));
    }
    let doc = trajectory(&steps.join(","));
    let round = last_round(&doc).expect("real round survives 20 trailing injected steps");
    assert_eq!(round, 0..41);

    let (messages, visible) = prompt_with_evidence(&doc, round);
    let prompt = &messages[1].content;
    assert!(
        prompt.contains("最终交付答案"),
        "final answer at step 21 must not be displaced by trailing injected steps: {prompt}"
    );
    assert!(
        !prompt.contains("<local-command-stdout>"),
        "injected bookkeeping steps must not fill the judge transcript: {prompt}"
    );
    assert!(
        visible.contains(&21),
        "step 21 must remain citable in the visible set"
    );
    assert!(
        !visible.contains(&41),
        "excluded injected steps must not enter the visible citation set"
    );
}

#[test]
fn trailing_structured_content_part_reminder_does_not_hijack_final_round() {
    let doc = trajectory(
        r#"{"step_id": 1, "source": "user", "message": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>\n修复解析器"}]},
           {"step_id": 2, "source": "agent", "message": "已修复"},
           {"step_id": 3, "source": "user", "message": [{"type": "text", "text": "<system-reminder>post-hook</system-reminder>"}]}"#,
    );
    let round = last_round(&doc).expect("structured reminder must not hijack last_round");
    assert_eq!(round, 0..3);
    let messages = build_messages(&doc, round);
    assert!(messages[1].content.contains("修复解析器"));
    assert!(messages[1].content.contains("已修复"));
    assert!(!messages[1].content.contains("<system-reminder>"));
}

#[test]
fn llm_call_errors_keep_the_provider_source() {
    let doc = trajectory(r#"{"step_id": 1, "source": "user", "message": "判断这一轮"}"#);
    let client = LlmClient::with_config("http://127.0.0.1:1/v1", "test-key", "test-model");
    let error = actix_web::rt::System::new()
        .block_on(judge_last_round(&client, &doc))
        .unwrap_err();
    match error {
        JudgeError::Call(message) => assert!(
            message.contains("Http client error"),
            "the provider source must survive JudgeError::Call: {message}"
        ),
        other => panic!("expected a provider call failure, got {other:?}"),
    }
}
