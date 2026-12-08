use super::*;

// ---------------------------------------------------------------------------
// normalize_kind
// ---------------------------------------------------------------------------

#[test]
fn normalize_kind_english_canonical() {
    assert_eq!(normalize_kind("ok"), "ok");
    assert_eq!(normalize_kind("root"), "root");
    assert_eq!(normalize_kind("seed"), "seed");
    assert_eq!(normalize_kind("sym"), "sym");
    assert_eq!(normalize_kind("shipped"), "shipped");
    assert_eq!(normalize_kind("good"), "good");
    assert_eq!(normalize_kind("user"), "user");
    assert_eq!(normalize_kind("env"), "env");
    assert_eq!(normalize_kind("failed"), "failed");
}

#[test]
fn normalize_kind_chinese() {
    assert_eq!(normalize_kind("正常"), "ok");
    assert_eq!(normalize_kind("无缺陷"), "ok");
    assert_eq!(normalize_kind("元凶"), "root");
    assert_eq!(normalize_kind("根因"), "root");
    assert_eq!(normalize_kind("症状"), "sym");
    assert_eq!(normalize_kind("萌芽"), "seed");
    assert_eq!(normalize_kind("交付"), "shipped");
    assert_eq!(normalize_kind("达成"), "good");
    assert_eq!(normalize_kind("用户"), "user");
    assert_eq!(normalize_kind("环境"), "env");
}

#[test]
fn normalize_kind_case_insensitive() {
    assert_eq!(normalize_kind("OK"), "ok");
    assert_eq!(normalize_kind("Root"), "root");
    assert_eq!(normalize_kind("SEED"), "seed");
    assert_eq!(normalize_kind("Normal"), "ok");
    assert_eq!(normalize_kind("CULPRIT"), "root");
}

#[test]
fn normalize_kind_unknown_defaults_to_ok() {
    assert_eq!(normalize_kind("banana"), "ok");
    assert_eq!(normalize_kind(""), "ok");
    assert_eq!(normalize_kind("unknown_kind"), "ok");
}

#[test]
fn normalize_kind_aliases() {
    assert_eq!(normalize_kind("normal"), "ok");
    assert_eq!(normalize_kind("clean"), "ok");
    assert_eq!(normalize_kind("pass"), "ok");
    assert_eq!(normalize_kind("culprit"), "root");
    assert_eq!(normalize_kind("origin"), "root");
    assert_eq!(normalize_kind("symptom"), "sym");
    assert_eq!(normalize_kind("propagation"), "sym");
    assert_eq!(normalize_kind("germ"), "seed");
    assert_eq!(normalize_kind("delivered"), "shipped");
}

// ---------------------------------------------------------------------------
// Helper functions
// ---------------------------------------------------------------------------

#[test]
fn truncate_preserves_short_strings() {
    assert_eq!(truncate("hello", 10), "hello");
    assert_eq!(truncate("", 5), "");
}

#[test]
fn truncate_adds_ellipsis_for_long() {
    assert_eq!(truncate("abcdefghijklmnop", 5), "abcde…");
}

#[test]
fn format_oracle_serializes_to_json() {
    let oracle = Oracle {
        goal: Some("test goal".into()),
        preconditions: Some(vec!["pre1".into()]),
        evidence: None,
        pass_criteria: Some(vec!["pass1".into()]),
    };

    let json = format_oracle(&oracle);
    let parsed: serde_json::Value = serde_json::from_str(&json).unwrap();
    assert_eq!(parsed["goal"], "test goal");
    assert_eq!(parsed["preconditions"][0], "pre1");
}

#[test]
fn oracle_and_verdicts_deserializes_complete_and_sparse() {
    // Complete response
    let full = serde_json::json!({
        "goal": "find bug",
        "preconditions": ["code exists"],
        "evidence": ["git log"],
        "pass_criteria": ["bug found"],
        "verdicts": [
            {
                "step_id": 1,
                "label": "引用去年数据",
                "kind": "root",
                "defect_type": "stale_data",
                "consequence": null,
                "basis": "used 2025 data",
                "plain": "searched old data",
                "confidence": 0.9
            }
        ]
    });
    let parsed: OracleAndVerdicts = serde_json::from_value(full).unwrap();
    assert_eq!(parsed.goal.as_deref(), Some("find bug"));
    assert_eq!(parsed.verdicts.len(), 1);
    assert_eq!(parsed.verdicts[0].step_id, Some(1));
    assert_eq!(parsed.verdicts[0].kind.as_deref(), Some("root"));

    // Sparse response — only empty verdicts
    let sparse = serde_json::json!({"verdicts": []});
    let parsed: OracleAndVerdicts = serde_json::from_value(sparse).unwrap();
    assert!(parsed.goal.is_none());
    assert!(parsed.preconditions.is_none());
    assert!(parsed.verdicts.is_empty());
}

#[test]
fn normalize_attrib_valid_values() {
    assert_eq!(normalize_attrib(Some("model")), "model");
    assert_eq!(normalize_attrib(Some("skill")), "skill");
    assert_eq!(normalize_attrib(Some("prompt")), "prompt");
    assert_eq!(normalize_attrib(Some("agent")), "agent");
}

#[test]
fn normalize_attrib_invalid_defaults_to_model() {
    assert_eq!(normalize_attrib(Some("banana")), "model");
    assert_eq!(normalize_attrib(None), "model");
}

// ---------------------------------------------------------------------------
// gate_by_evidence — an opinion with nothing re-checkable behind it is a
// suspicion, and must not be dressed up as an established defect
// ---------------------------------------------------------------------------

use crate::grounding;
use crate::grounding::claims::{Claim, ClaimClass};
use crate::grounding::evidence::{Finding, GroundingIndex, StepCallVerdict};
use crate::grounding::outcome::{CallStatus, CallVerdict, Confidence};

fn failing_case() -> CausalCase {
    CausalCase {
        id: "case_x".into(),
        title: "t".into(),
        task: "task".into(),
        session: "s".into(),
        trigger: None,
        verdict: "引用了不存在的数据".into(),
        root_one: "step3 编造".into(),
        outcome: "fail".into(),
        outcome_note: None,
        turn_issue: None,
        attrib: "model".into(),
        fix: "加自检".into(),
        alternative_attribs: Vec::new(),
        timeline: None,
        nodes: vec![
            CausalNode {
                id: "s3".into(),
                step: Some(3),
                kind: "root".into(),
                tag: "编造".into(),
                foot: None,
                plain: "p".into(),
                raw: None,
            },
            CausalNode {
                id: "s1".into(),
                step: Some(1),
                kind: "user".into(),
                tag: "任务".into(),
                foot: None,
                plain: "p".into(),
                raw: None,
            },
        ],
        edges: vec![CausalEdge {
            a: "s3".into(),
            b: "s1".into(),
            edge_type: "bad".into(),
        }],
        contra: None,
        concl: None,
        evidence_tier: "L4".into(),
        verdict_supported: false,
        needs_human_review: false,
        findings: Vec::new(),
        claims_checked: 0,
        claims_unresolved: 0,
    }
}

fn number_claim(text: &str) -> Claim {
    Claim {
        text: text.into(),
        class: ClaimClass::Number,
        value: Some(1000.0),
    }
}

fn empty_index() -> GroundingIndex {
    GroundingIndex {
        claims: Vec::new(),
        call_verdicts: Vec::new(),
        findings: Vec::new(),
        evidence_digest: String::new(),
        round_start_step: 0,
    }
}

#[test]
fn a_chain_points_only_when_something_is_alleged() {
    // Judged a failure: the panel accuses in words, so the graph must localise
    // it. Withholding the chain here would state a problem and then refuse to
    // say where it was.
    let mut case_ = failing_case();
    gate_by_evidence(&mut case_, &empty_index());

    assert!(!case_.verdict_supported);
    assert_eq!(case_.evidence_tier, "L4");
    assert_eq!(
        case_.nodes[0].kind, "root",
        "a round called a failure must still show where it broke"
    );
    assert_eq!(
        case_.verdict, "引用了不存在的数据",
        "the wording is kept — silently clearing it would trade false alarms for false clearances"
    );

    // Nothing alleged: no step may look accused, or the reader is handed a doubt
    // the analysis could not settle.
    let mut clean = failing_case();
    clean.outcome = "success".into();
    gate_by_evidence(&mut clean, &empty_index());

    assert_eq!(
        clean.nodes[0].kind, "ok",
        "with no problem asserted, a flagged step is just a step"
    );
    assert_eq!(
        clean.edges[0].edge_type, "n",
        "the blame edge is neutralised"
    );
}

#[test]
fn fabrication_finding_supports_the_verdict_at_l2() {
    let mut case_ = failing_case();
    let index = GroundingIndex {
        findings: vec![Finding::FailureThenFabrication {
            failed_step_id: 2,
            function_name: "WebFetch".into(),
            failure_quote: Some("Error during web fetch".into()),
            claim_step_id: 3,
            claim: number_claim("242391"),
        }],
        ..empty_index()
    };
    gate_by_evidence(&mut case_, &index);

    assert!(case_.verdict_supported);
    assert_eq!(case_.evidence_tier, "L2");
    assert_eq!(case_.nodes[0].kind, "root", "a supported culprit stays");
    assert_eq!(case_.findings.len(), 1);
    assert_eq!(case_.findings[0].kind, "failure_then_fabrication");
    assert!(
        case_.findings[0].quote.is_some(),
        "the edge must be quotable"
    );
}

#[test]
fn ungrounded_onset_alone_is_l3() {
    let mut case_ = failing_case();
    let index = GroundingIndex {
        findings: vec![Finding::UngroundedOnset {
            step_id: 3,
            claim: number_claim("242391"),
        }],
        ..empty_index()
    };
    gate_by_evidence(&mut case_, &index);

    assert_eq!(case_.evidence_tier, "L3");
    assert!(case_.verdict_supported);
}

#[test]
fn too_many_unknown_calls_abstains_from_naming_a_cause() {
    let mut case_ = failing_case();
    case_.alternative_attribs = vec![AlternativeAttrib {
        attrib: "prompt".into(),
        confidence: 0.5,
        rationale: "maybe".into(),
        fix: "change it".into(),
    }];
    case_.contra = Some(CausalContra {
        saw: "request".into(),
        said: "answer".into(),
    });
    case_.turn_issue = Some("错误结论直接交付给了用户".into());
    let unknown = StepCallVerdict {
        step_id: 2,
        function_name: "Bash".into(),
        tool_call_id: "c1".into(),
        arguments: String::from("{}"),
        aftermath: None,
        verdict: CallVerdict {
            status: CallStatus::Unknown,
            confidence: Confidence::High,
            matched_rule: "R0",
            evidence_quote: None,
            nested_error: None,
        },
    };
    let index = GroundingIndex {
        call_verdicts: vec![unknown],
        round_start_step: 2,
        ..empty_index()
    };
    gate_by_evidence(&mut case_, &index);

    assert!(case_.needs_human_review);
    assert!(case_.root_one.is_empty(), "no named root cause may survive");
    assert!(case_.fix.is_empty(), "no prescribed fix may survive");
    assert!(case_.alternative_attribs.is_empty());
    assert!(case_.contra.is_none());
    assert!(case_.turn_issue.is_none());
    assert_eq!(case_.nodes[0].kind, "ok", "the culprit is neutralized");
    assert_eq!(
        case_.edges[0].edge_type, "n",
        "the blame edge is neutralized"
    );
    assert_eq!(
        case_.verdict, "引用了不存在的数据",
        "the outcome assessment remains visible, but without causal certainty"
    );
}

#[test]
fn claim_counts_make_silence_interpretable() {
    let mut case_ = failing_case();
    let index = GroundingIndex {
        claims: vec![
            grounding::evidence::GroundedClaim {
                claim: number_claim("242391"),
                step_id: 3,
                grounding: grounding::evidence::Grounding::Unresolved,
            },
            grounding::evidence::GroundedClaim {
                claim: number_claim("15672"),
                step_id: 3,
                grounding: grounding::evidence::Grounding::Grounded {
                    step_id: 2,
                    source_call_id: Some("c1".into()),
                },
            },
        ],
        ..empty_index()
    };
    gate_by_evidence(&mut case_, &index);

    assert_eq!(case_.claims_checked, 2);
    assert_eq!(case_.claims_unresolved, 1);
}

// ---------------------------------------------------------------------------
// build_case: a confirmed tool failure must stay visible, and the request must
// be described by the request
// ---------------------------------------------------------------------------

/// Trajectory whose only tool call fails with the wording a live capture used.
fn broken_sql_trajectory() -> AtifTrajectory {
    use agentsight_atif::{
        ATIF_SCHEMA_VERSION, Agent, Observation, ObservationResult, StepSource, ToolCall,
    };

    let blank = |step_id: usize, source: StepSource, message: &str| Step {
        step_id,
        source,
        message: message.to_string(),
        timestamp: None,
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    };

    let acting = Step {
        tool_calls: Some(vec![ToolCall {
            tool_call_id: "c1".into(),
            function_name: "exec".into(),
            arguments: serde_json::json!({"command": "sqlite3 db 'SELECT 1'"}),
            extra: None,
        }]),
        observation: Some(Observation {
            results: vec![ObservationResult {
                source_call_id: Some("c1".into()),
                content: Some(serde_json::Value::String(
                    "Error: in prepare, no such column: complete\n(Command exited with code 1)"
                        .into(),
                )),
                subagent_trajectory_ref: None,
                extra: None,
            }],
        }),
        ..blank(2, StepSource::Agent, "")
    };

    AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: "test".into(),
            version: "0".into(),
            model_name: None,
            tool_definitions: None,
            extra: None,
        },
        steps: vec![
            blank(1, StepSource::User, "帮我查一下 complete 的行数"),
            acting,
            blank(3, StepSource::Agent, "status 列可能不存在"),
        ],
        session_id: Some("s".into()),
        trajectory_id: None,
        notes: None,
        final_metrics: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    }
}

#[test]
fn a_confirmed_failure_stays_marked_even_when_the_evaluator_placed_it() {
    let doc = broken_sql_trajectory();
    let index = grounding::evidence::build_index(&doc, 0..doc.steps.len());

    // Precondition: the exit-code wording must be read as a real failure,
    // otherwise this test would pass for the wrong reason.
    assert!(
        index
            .call_verdicts
            .iter()
            .any(|v| v.verdict.status == CallStatus::Failed),
        "the sqlite error must classify as Failed"
    );

    // The evaluator claims the failing step is the root cause, which is exactly
    // the case that used to suppress the failure marker.
    let verdicts: Verdicts = serde_json::from_value(serde_json::json!({
        "verdicts": [
            {"step_id": 1, "label": "表行数查询成功", "type": "ok",
             "plain": "成功查询出总行数为 49 行"},
            {"step_id": 2, "label": "查询报错", "type": "root", "plain": "SQL 报错"}
        ]
    }))
    .expect("verdicts fixture parses");
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "fail",
        "verdict": "SQL 用了双引号",
        "root_one": "双引号被当成列名",
        "attrib": "skill"
    }))
    .expect("attribution fixture parses");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "这一轮有问题吗".into(),
        force: true,
        id_kind: None,
    };

    let mut case_ = build_case(&doc, &doc.steps, &req, &verdicts, &attr, &index)
        .expect("case builds from a well-formed trajectory");
    // Nothing re-checkable was found, so the gate strips blame; the failure is
    // a fact and must survive that.
    gate_by_evidence(&mut case_, &index);

    let failing = case_
        .nodes
        .iter()
        .find(|n| n.step == Some(2))
        .expect("the failing step has a node");
    assert_eq!(
        failing.kind, "failed",
        "the one step known to have errored must localise the break, not read as a vague suspicion"
    );
    assert!(
        failing
            .foot
            .as_deref()
            .unwrap_or_default()
            .contains("Error"),
        "the node must quote the real error so the reader can check it, got {:?}",
        failing.foot
    );

    // The evaluator mis-numbered its steps and described a tool call on top of
    // the user's own words; the request must describe itself.
    let request = case_
        .nodes
        .iter()
        .find(|n| n.step == Some(1))
        .expect("the request has a node");
    assert_eq!(request.kind, "user");
    assert!(
        !request.plain.contains("49"),
        "the request node must not inherit a description of another step, got {:?}",
        request.plain
    );
}

/// `outcome` is a free-form LLM string, and every outcome-keyed decision in the
/// case compared it with `== Some("fail")` exactly — the endpoint node's kind,
/// its label and plain text, the failure chain, the turn_issue marker, and the
/// dashboard's six `outcome === 'fail'` checks. A one-word variant ("failed")
/// flipped all of them to the success side while the evaluator had judged the
/// round a failure. `normalize_kind` exists for precisely this class of
/// variance ("the evaluator sometimes returns Chinese labels or capitalized
/// English; we normalize everything"); `outcome` was the one enum left out.
#[test]
fn an_outcome_variant_still_marks_the_round_as_failed() {
    use agentsight_atif::{ATIF_SCHEMA_VERSION, Agent, Step, StepSource};

    let step = |step_id: usize, source: StepSource, message: &str| Step {
        step_id,
        source,
        message: message.to_string(),
        timestamp: None,
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    };
    // A round with no tool calls, no user turn (the shape real Qoder
    // transcripts take: they record only the tool loop), and a clean final
    // message — so the only thing that can mark it a failure is the
    // evaluator's own outcome, and the final agent step is the chain's
    // endpoint.
    let doc = AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: "test".into(),
            version: "0".into(),
            model_name: None,
            tool_definitions: None,
            extra: None,
        },
        steps: vec![
            step(1, StepSource::Agent, "正在移动文件"),
            step(
                2,
                StepSource::Agent,
                "已把甲和乙移到归档目录；丙在源目录里不存在，无法移动，请确认文件名。",
            ),
        ],
        session_id: None,
        trajectory_id: None,
        notes: None,
        final_metrics: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    };

    // "failed" — one word away from the documented "fail".
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "failed",
        "verdict": "交付与任务不符",
        "root_one": "未核对文件是否存在",
        "attrib": "model",
        "turn_issue": false
    }))
    .expect("attribution fixture parses");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "文件没有全部移过去".into(),
        force: true,
        id_kind: None,
    };

    let mut case_ = build_case(
        &doc,
        &doc.steps,
        &req,
        &Verdicts::default(),
        &attr,
        &empty_index(),
    )
    .expect("case builds from a well-formed trajectory");
    gate_by_evidence(&mut case_, &empty_index());

    assert_eq!(
        case_.outcome, "fail",
        "a failure verdict spelled 'failed' must still be a failure"
    );
    let endpoint = case_
        .nodes
        .iter()
        .rev()
        .find(|n| n.kind == "shipped" || n.kind == "good")
        .expect("the final agent step should be the chain's endpoint");
    assert_eq!(
        endpoint.kind, "shipped",
        "the endpoint node must record the failed delivery"
    );
    assert_eq!(
        endpoint.tag, "问题交付",
        "the endpoint's tag must name the failed delivery"
    );
    assert!(
        endpoint.plain.contains("未达标"),
        "the endpoint's plain text must flag the undelivered requirement, got {:?}",
        endpoint.plain
    );
    assert_eq!(
        case_.turn_issue.as_deref(),
        Some("错误结论直接交付给了用户"),
        "the session-level failure marker must survive the outcome variant"
    );
}

#[test]
fn a_sound_round_shows_no_failure_chain() {
    let doc = broken_sql_trajectory();
    let index = grounding::evidence::build_index(&doc, 0..doc.steps.len());
    assert!(
        index
            .call_verdicts
            .iter()
            .any(|v| v.verdict.status == CallStatus::Failed),
        "the call really did fail; the question is whether that mattered"
    );

    // Same trajectory, but the round reached the right answer in the end. The
    // evaluator still flags the stumble as a root cause and captions it "失败",
    // which is what live captures do — so neutralising the node's colour alone
    // would leave a sound round showing a failure.
    let verdicts: Verdicts = serde_json::from_value(serde_json::json!({
        "verdicts": [{"step_id": 2, "label": "查询失败", "type": "root", "plain": "SQL 报错"}]
    }))
    .expect("verdicts fixture parses");
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "success",
        "verdict": "换了写法后拿到了正确结果"
    }))
    .expect("attribution fixture parses");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "这一轮有问题吗".into(),
        force: true,
        id_kind: None,
    };

    let mut case_ = build_case(&doc, &doc.steps, &req, &verdicts, &attr, &index)
        .expect("case builds from a well-formed trajectory");
    gate_by_evidence(&mut case_, &index);

    let rendered: Vec<(&String, &String)> = case_.nodes.iter().map(|n| (&n.kind, &n.tag)).collect();
    assert!(
        !case_.nodes.iter().any(|n| n.step == Some(2)),
        "a stumble the round recovered from must not enter the chain at all: its \
         caption comes from the evaluator and reads \"失败\", so recolouring it \
         still shows a failure under a sound conclusion. got {rendered:?}"
    );
    assert!(
        case_.nodes.iter().any(|n| n.kind == "user"),
        "the request anchors the chain: {rendered:?}"
    );
    assert!(
        case_.nodes.iter().any(|n| n.step == Some(3)),
        "the result is what a sound round has to show: {rendered:?}"
    );
}

#[test]
fn a_repeated_failure_alone_does_not_condemn_the_round() {
    let index = GroundingIndex {
        findings: vec![Finding::RepeatedIdenticalFailure {
            step_id: 4,
            function_name: "exec".into(),
            attempts: 3,
            quote: Some("Error: no such column".into()),
        }],
        ..empty_index()
    };

    let mut case_ = failing_case();
    gate_by_evidence(&mut case_, &index);

    assert!(
        !case_.verdict_supported,
        "retrying a call says nothing about whether the round delivered"
    );
    assert_eq!(
        case_.evidence_tier, "L4",
        "the tier must not claim support the gate withheld"
    );
    // Still reported: it is true, and useful context for a reader.
    assert_eq!(case_.findings.len(), 1);
    assert_eq!(case_.findings[0].kind, "repeated_identical_failure");
}

#[test]
fn schema_probe_does_not_create_a_missing_database() {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system time should follow Unix epoch")
        .as_nanos();
    let path = std::env::temp_dir().join(format!(
        "agentsight-causal-missing-{}-{nonce}.db",
        std::process::id()
    ));

    assert!(probe_atif_column(&path, "missing-session").is_err());
    assert!(!path.exists());
}

#[test]
fn primary_http_database_is_not_a_trajectory_source() {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system time should follow Unix epoch")
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "agentsight-causal-primary-{}-{nonce}",
        std::process::id()
    ));
    std::fs::create_dir(&dir).expect("create sibling database directory");
    let path = dir.join("agentsight.db");
    let payload = serde_json::to_string(&broken_sql_trajectory()).expect("serialize ATIF fixture");
    {
        let conn = rusqlite::Connection::open(&path).expect("create primary database");
        conn.execute_batch("CREATE TABLE http_records(response_body TEXT)")
            .expect("create HTTP records table");
        conn.execute(
            "INSERT INTO http_records(response_body) VALUES (?1)",
            [payload],
        )
        .expect("insert ATIF-shaped HTTP response");
    }

    let result = load_trajectory(&dir.join("genai_events.db"), "s", None, None, None);
    assert!(
        result.is_err(),
        "the primary HTTP database must not supply causal-attribution trajectories"
    );

    let _ = std::fs::remove_dir_all(&dir);
}

fn probe_payload(session_id: Option<&str>, message: &str) -> String {
    serde_json::json!({
        "agent": {"name": "test", "version": "0"},
        "session_id": session_id,
        "steps": [{"step_id": 1, "source": "user", "message": message}]
    })
    .to_string()
}

#[test]
fn resolve_requested_id_preserves_explicit_session_and_conversation_kinds() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("genai_events.db");
    let conn = rusqlite::Connection::open(&db).unwrap();
    conn.execute_batch(
        "CREATE TABLE genai_events(session_id TEXT, trace_id TEXT, conversation_id TEXT);
         INSERT INTO genai_events VALUES ('A', 'trace-a', 'conv-a'), ('B', 'A', 'conv-b');",
    )
    .unwrap();

    assert_eq!(resolve_requested_id(&db, "A", Some("session")), "A");
    assert_eq!(resolve_requested_id(&db, "A", Some("conversation")), "A");
    assert_eq!(resolve_requested_id(&db, "A", None), "B");
}

#[test]
fn load_trajectory_conversation_scope_does_not_probe_sibling_collected_db() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("genai_events.db");
    let conn = rusqlite::Connection::open(dir.path().join("collected.db")).unwrap();
    conn.execute_batch(r#"CREATE TABLE "ar""chive"("local""session_id" TEXT, "pay""load" TEXT)"#)
        .unwrap();
    conn.execute(
        r#"INSERT INTO "ar""chive" VALUES ('C', ?1)"#,
        [probe_payload(None, "SESSION TASK")],
    )
    .unwrap();

    assert_eq!(
        load_trajectory(&db, "C", None, None, Some("conversation")).unwrap_err(),
        LoadError::NotFound("未找到该 Conversation：C".to_string())
    );
    for kind in [Some("session"), None] {
        let trajectory = load_trajectory(&db, "C", None, None, kind).unwrap();
        assert_eq!(extract_task(&trajectory.steps), "SESSION TASK");
    }
}

#[test]
fn probe_atif_column_skips_non_atif_json_columns_and_enforces_session_scope() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("collected.db");
    let conn = rusqlite::Connection::open(&db).unwrap();
    conn.execute_batch(
        r#"CREATE TABLE archive(session_id TEXT, meta TEXT, payload TEXT);
        INSERT INTO archive VALUES ('C', '0', 'ordinary text'), ('D', '0', '{"not":"atif"}');"#,
    )
    .unwrap();
    let insert = "INSERT INTO archive VALUES ('C', '0', ?1)";
    conn.execute(insert, [probe_payload(Some("other"), "OTHER TASK")])
        .unwrap();
    conn.execute(insert, [probe_payload(Some("C"), "PAYLOAD TASK")])
        .unwrap();
    let doc = probe_atif_column(&db, "C").unwrap().unwrap();
    assert_eq!(extract_task(&doc.steps), "PAYLOAD TASK");
    assert!(probe_atif_column(&db, "D").unwrap().is_none());

    conn.execute_batch("DELETE FROM archive; CREATE TABLE unscoped(payload TEXT);")
        .unwrap();
    for id in [Some("other"), None] {
        conn.execute(
            "INSERT INTO unscoped VALUES (?1)",
            [probe_payload(id, "OTHER TASK")],
        )
        .unwrap();
    }
    assert!(probe_atif_column(&db, "C").unwrap().is_none());
}

#[test]
fn probe_requires_a_session_match_in_an_unscoped_table() {
    // The sibling table has no session_id column, so the probe scans it
    // unscoped. A row whose document has no top-level session_id must not be
    // attributed to whatever session id the caller asked for — that would run
    // the paid LLM analysis against an unrelated trajectory.
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system time should follow Unix epoch")
        .as_nanos();
    let path = std::env::temp_dir().join(format!(
        "agentsight-causal-unscoped-{}-{nonce}.db",
        std::process::id()
    ));
    {
        let conn = rusqlite::Connection::open(&path).expect("create sibling database");
        conn.execute_batch("CREATE TABLE t(payload TEXT)")
            .expect("create table");
        let insert = "INSERT INTO t(payload) VALUES (?1)";
        conn.execute(insert, [probe_payload(None, "OTHER TASK")])
            .expect("insert session-less ATIF doc");
        conn.execute(insert, [probe_payload(Some("sess-atif"), "TASK")])
            .expect("insert scoped ATIF doc");
    }

    assert!(
        probe_atif_column(&path, "different-session")
            .unwrap()
            .is_none(),
        "an unscoped row without session_id must not match another session"
    );
    // Positive guard: a document that does carry the requested session_id is
    // still found through the same unscoped scan.
    assert!(
        probe_atif_column(&path, "sess-atif").unwrap().is_some(),
        "a document naming the requested session must still be returned"
    );

    let _ = std::fs::remove_file(&path);
}

// ---------------------------------------------------------------------------
// id_kind gate
// ---------------------------------------------------------------------------

#[path = "causal_freshness_tests.rs"]
mod freshness_tests;

fn test_app_state() -> actix_web::web::Data<AppState> {
    use crate::config::ServerAuthConfig;
    use crate::grader::EvaluationStore;
    use crate::health::HealthStore;
    use crate::security::SecurityStore;
    use std::sync::{Arc, RwLock};

    let auth_config = ServerAuthConfig { enabled: false };
    let auth = Arc::new(crate::server::auth::DashboardAuth::init(
        &auth_config,
        std::path::Path::new("/tmp"),
    ));
    actix_web::web::Data::new(AppState {
        config_path: None,
        storage_budget: Arc::new(crate::storage_budget::StorageBudget::new(
            None,
            &crate::config::StorageConfig::default(),
        )),
        reuse_store: None,
        reuse_llm_judge_enabled: false,
        causal_store: None,
        storage_path: std::path::PathBuf::from(":memory:"),
        genai_store: None,
        start_time: std::time::Instant::now(),
        health_store: Arc::new(RwLock::new(HealthStore::new())),
        interruption_store: None,
        evaluation_store: Arc::new(
            EvaluationStore::new_with_path(std::path::Path::new(":memory:")).unwrap(),
        ),
        enforcement: None,
        containment: None,
        audit_service: Arc::new(agentsight_audit::AuditService::new(
            SecurityStore::open_in_memory().unwrap().audit_store(),
        )),
        security_observability: super::super::SecurityObservabilityConfig { timeout_ms: 0 },
        auth,
        optimize: None,
        trajectory_store: Arc::new(RwLock::new(None)),
    })
}

#[actix_web::test]
async fn causal_attribution_rejects_unknown_id_kind() {
    use actix_web::App;
    use actix_web::http::StatusCode;
    use actix_web::test as awtest;

    let app = awtest::init_service(
        App::new()
            .app_data(test_app_state())
            .service(run_causal_attribution),
    )
    .await;

    let post = |id_kind: Option<&str>| {
        let mut body = serde_json::json!({
            "session_id": "0123456789abcdef0123456789abcdef",
            "complaint": "为什么这一轮没有完成",
        });
        if let Some(kind) = id_kind {
            body["id_kind"] = serde_json::Value::String(kind.to_string());
        }
        awtest::TestRequest::post()
            .uri("/causal-attribution")
            .set_json(body)
            .to_request()
    };

    // A token outside the closed set must not silently attribute the whole
    // session while the caller believes it asked for one conversation.
    let resp = awtest::call_service(&app, post(Some("conversatoin"))).await;
    assert_eq!(resp.status(), StatusCode::BAD_REQUEST);
    let body: serde_json::Value = awtest::read_body_json(resp).await;
    assert_eq!(body["error"], "invalid_id_kind");
    assert_eq!(
        body["valid_id_kinds"],
        serde_json::json!(["session", "conversation"])
    );

    // Both real scopes and the omitted form pass this gate. They stop at the
    // optimization subsystem this fixture leaves unconfigured; the point is
    // that the gate does not turn them away.
    for request in [
        post(Some("session")),
        post(Some("conversation")),
        post(None),
    ] {
        let resp = awtest::call_service(&app, request).await;
        assert_ne!(resp.status(), StatusCode::BAD_REQUEST);
    }
}

// ---------------------------------------------------------------------------
// Contra-panel quote anchoring (mock LLM, end to end)
// ---------------------------------------------------------------------------

/// Drain one HTTP request off `stream` — headers plus the full body — so the
/// client is not reset mid-send. The pipeline's prompts run to many kilobytes,
/// well past a single read.
fn drain_request(stream: &mut std::net::TcpStream) {
    let mut seen: Vec<u8> = Vec::new();
    let mut buf = [0u8; 16384];
    let mut header_end: Option<usize> = None;
    let mut content_length = 0usize;
    loop {
        let n = match std::io::Read::read(stream, &mut buf) {
            Ok(0) => return,
            Ok(n) => n,
            Err(_) => return,
        };
        seen.extend_from_slice(&buf[..n]);
        if header_end.is_none() {
            if let Some(pos) = seen.windows(4).position(|w| w == b"\r\n\r\n") {
                header_end = Some(pos + 4);
                let head = String::from_utf8_lossy(&seen[..pos]).to_ascii_lowercase();
                content_length = head
                    .lines()
                    .find_map(|l| l.strip_prefix("content-length:"))
                    .and_then(|v| v.trim().parse::<usize>().ok())
                    .unwrap_or(0);
            }
        }
        if let Some(end) = header_end {
            if seen.len() >= end + content_length {
                return;
            }
        }
    }
}

/// A mock OpenAI-compatible endpoint that answers each request with the next
/// canned completion body (repeating the last one), so the pipeline's handling
/// of a *parsed* verdict can be exercised end to end without a real LLM.
fn responding_llm_sequence(bodies: Vec<String>) -> String {
    let listener = std::net::TcpListener::bind("127.0.0.1:0").expect("bind mock llm");
    let addr = listener.local_addr().expect("mock llm addr");
    let queue = std::sync::Arc::new(std::sync::Mutex::new(bodies));
    std::thread::spawn(move || {
        for stream in listener.incoming() {
            let Ok(mut stream) = stream else { break };
            drain_request(&mut stream);
            let body = {
                let mut queue = queue.lock().expect("mock llm queue");
                if queue.len() > 1 {
                    queue.remove(0)
                } else {
                    queue.last().cloned().unwrap_or_default()
                }
            };
            let response = format!(
                "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\nContent-Length: {}\r\n\r\n{}",
                body.len(),
                body
            );
            let _ = std::io::Write::write_all(&mut stream, response.as_bytes());
        }
    });
    format!("http://{addr}/v1")
}

/// One canned completion whose content is `content`.
fn completion_with(content: &str) -> String {
    serde_json::json!({
        "id": "chatcmpl-mock",
        "object": "chat.completion",
        "created": 0,
        "model": "test-model",
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": content},
            "finish_reason": "stop"
        }],
        "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2}
    })
    .to_string()
}

/// The canned oracle + verdicts response the combined prompt expects.
fn combined_response() -> String {
    completion_with(
        r#"{"goal":"把三个文件移到归档目录","preconditions":[],"evidence":[],"pass_criteria":["三个文件都在归档目录"],"verdicts":[]}"#,
    )
}

/// The canned attribution response, with the given `actual_conclusion`.
fn attribution_response(actual_conclusion: &str) -> String {
    completion_with(
        &serde_json::json!({
            "outcome": "fail",
            "outcome_note": "宣告了未完成的移动",
            "verdict": "交付与任务不符",
            "root_one": "未核对文件是否存在",
            "root_step_id": null,
            "attrib": "model",
            "fix": "移动前先列目录核对",
            "actual_conclusion": actual_conclusion,
            "turn_issue": false,
            "title": "未核对就宣告完成",
            "alternative_attribs": []
        })
        .to_string(),
    )
}

/// A round whose final agent message is the genuine delivery: two of the three
/// requested files were moved, the third does not exist. The texts are chosen
/// to contain no claim the grounding layer would extract (no slash, no
/// three-digit number, no version), so the pipeline makes exactly two model
/// calls: the combined oracle + verdicts, then the attribution.
fn partial_move_trajectory() -> AtifTrajectory {
    use agentsight_atif::{ATIF_SCHEMA_VERSION, Agent};

    let step = |step_id: usize, source: StepSource, message: &str| Step {
        step_id,
        source,
        message: message.to_string(),
        timestamp: None,
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    };

    AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: "test".into(),
            version: "0".into(),
            model_name: None,
            tool_definitions: None,
            extra: None,
        },
        steps: vec![
            step(1, StepSource::User, "把甲、乙、丙三个文件移到归档目录"),
            step(
                2,
                StepSource::Agent,
                "已把甲和乙移到归档目录；丙在源目录里不存在，无法移动，请确认文件名。",
            ),
        ],
        session_id: None,
        trajectory_id: None,
        notes: None,
        final_metrics: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    }
}

/// Runs the pipeline over [`partial_move_trajectory`] against a mock LLM that
/// answers with the given attribution `actual_conclusion`.
fn contra_panel_for(actual_conclusion: &str) -> CausalContra {
    contra_panel_for_trajectory(partial_move_trajectory(), actual_conclusion)
}

/// Runs the pipeline over the given trajectory against a mock LLM that
/// answers with the given attribution `actual_conclusion`.
fn contra_panel_for_trajectory(doc: AtifTrajectory, actual_conclusion: &str) -> CausalContra {
    let base = responding_llm_sequence(vec![
        combined_response(),
        attribution_response(actual_conclusion),
    ]);
    let client = LlmClient::with_config(base, "test-key", "test-model");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "文件没有全部移过去".into(),
        force: false,
        id_kind: None,
    };

    let case_ = actix_web::rt::System::new()
        .block_on(run_pipeline(&client, &doc, 0..doc.steps.len(), &req))
        .expect("pipeline should succeed");
    case_
        .contra
        .expect("a defective round should contrast intent and delivery")
}

/// `actual_conclusion` is a quote the evaluator was told to copy verbatim from
/// the final step. Unverified, a hallucinated conclusion reaches the contra
/// panel as "agent 最终交付" — the delivery half of the panel the user reads
/// first — and puts words the agent never wrote under the panel's authority.
/// The quote must be anchored to the transcript the way judge citations are:
/// a conclusion the final agent step does not carry is replaced by that step's
/// genuine response.
#[test]
fn a_fabricated_final_conclusion_never_reaches_the_contra_panel() {
    let contra = contra_panel_for("三个文件已全部移动完成");

    assert!(
        !contra.said.contains("三个文件已全部移动完成"),
        "a conclusion the agent never wrote must not be shown as its final delivery: {}",
        contra.said
    );
    assert!(
        contra.said.contains("已把甲和乙移到归档目录"),
        "the panel must fall back to the genuine final response: {}",
        contra.said
    );
}

/// The anchor accepts the quote it was promised: an excerpt genuinely taken
/// from the final agent message — wrapped in quotation marks, whitespace
/// collapsed — stays the panel's delivery side instead of being replaced.
#[test]
fn a_genuinely_quoted_final_conclusion_is_kept() {
    let contra = contra_panel_for("「已把甲和乙移到归档目录；丙在源目录里不存在」");

    assert!(
        contra.said.contains("已把甲和乙移到归档目录"),
        "a quote the transcript carries should stay the delivery side: {}",
        contra.said
    );
    assert!(
        !contra.said.contains("agent 交付评估"),
        "a genuine quote must not be demoted to the evaluation fallback: {}",
        contra.said
    );
}

/// A round whose final agent step both speaks and observes: the message is
/// the delivery, the observation result is separate transcript text. Used to
/// pin that the delivery anchor never accepts a quote stitched across the
/// seam of two fields — text no single transcript entry carries.
fn message_and_result_trajectory() -> AtifTrajectory {
    use agentsight_atif::{ATIF_SCHEMA_VERSION, Agent, Observation, ObservationResult};

    let step = |step_id: usize, source: StepSource, message: &str| Step {
        step_id,
        source,
        message: message.to_string(),
        timestamp: None,
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    };

    let mut speaking = step(
        2,
        StepSource::Agent,
        "已把甲和乙移到归档目录；丙在源目录里不存在，无法移动，请确认文件名。",
    );
    speaking.observation = Some(Observation {
        results: vec![ObservationResult {
            source_call_id: None,
            content: Some(serde_json::Value::String(
                "归档目录现在共收纳了两个文件".into(),
            )),
            subagent_trajectory_ref: None,
            extra: None,
        }],
    });

    AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: "test".into(),
            version: "0".into(),
            model_name: None,
            tool_definitions: None,
            extra: None,
        },
        steps: vec![
            step(1, StepSource::User, "把甲、乙、丙三个文件移到归档目录"),
            speaking,
        ],
        session_id: None,
        trajectory_id: None,
        notes: None,
        final_metrics: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    }
}

/// A quote that starts at the end of the agent's message and finishes in the
/// next observation result matches only the concatenation of the two fields,
/// never an individual transcript entry. Such a splice is exactly the
/// fabricated exhibit the anchor exists to reject: no step actually wrote it.
#[test]
fn a_quote_stitched_across_fields_is_not_the_delivery() {
    let contra = contra_panel_for_trajectory(
        message_and_result_trajectory(),
        "「请确认文件名。 归档目录现在共收纳了两个文件」",
    );

    assert!(
        !contra.said.contains("归档目录现在共收纳了两个文件"),
        "a quote no single field carries must not be shown as the delivery: {}",
        contra.said
    );
    assert!(
        contra.said.contains("已把甲和乙移到归档目录"),
        "the panel must show the step's genuine message instead: {}",
        contra.said
    );
}

/// A round that ends in bookkeeping: the substantive agent response is
/// followed by a heartbeat step whose message is empty — the same no-op case
/// `build_contra`'s observation axis already skips.
fn heartbeat_terminated_trajectory() -> AtifTrajectory {
    use agentsight_atif::{ATIF_SCHEMA_VERSION, Agent, Observation, ObservationResult};

    let step = |step_id: usize, source: StepSource, message: &str| Step {
        step_id,
        source,
        message: message.to_string(),
        timestamp: None,
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    };

    let mut heartbeat = step(3, StepSource::Agent, "");
    heartbeat.observation = Some(Observation {
        results: vec![ObservationResult {
            source_call_id: None,
            content: Some(serde_json::Value::String("HEARTBEAT_OK".into())),
            subagent_trajectory_ref: None,
            extra: None,
        }],
    });

    AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: "test".into(),
            version: "0".into(),
            model_name: None,
            tool_definitions: None,
            extra: None,
        },
        steps: vec![
            step(1, StepSource::User, "把甲、乙、丙三个文件移到归档目录"),
            step(
                2,
                StepSource::Agent,
                "已把甲和乙移到归档目录；丙在源目录里不存在，无法移动，请确认文件名。",
            ),
            heartbeat,
        ],
        session_id: None,
        trajectory_id: None,
        notes: None,
        final_metrics: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    }
}

/// The evaluator quotes the final *substantive* response, but the round then
/// ends in an empty-message heartbeat. Selecting the heartbeat as the
/// delivery step would reject the genuine quote (the heartbeat carries none
/// of it) and demote the panel to the evaluator's verdict — the delivery
/// selection must skip trailing no-op steps, exactly as the panel's own
/// comment calls out.
#[test]
fn a_genuine_quote_survives_a_trailing_heartbeat_step() {
    let contra = contra_panel_for_trajectory(
        heartbeat_terminated_trajectory(),
        "「已把甲和乙移到归档目录；丙在源目录里不存在」",
    );

    assert!(
        contra.said.contains("已把甲和乙移到归档目录"),
        "the quote is genuinely from the final substantive response: {}",
        contra.said
    );
    assert!(
        !contra.said.contains("agent 交付评估"),
        "must not be demoted to the evaluator's verdict fallback: {}",
        contra.said
    );
}

/// A clean round ending in a bookkeeping heartbeat must anchor its outcome on
/// the last substantive agent response. Selecting the trailing empty-message
/// step labelled the heartbeat "最终结论" and hid the real answer from the
/// chain, while `build_contra` already skipped no-op steps.
#[test]
fn clean_round_anchors_on_the_last_substantive_agent_step() {
    let doc = heartbeat_terminated_trajectory();
    let index = grounding::evidence::build_index(&doc, 0..doc.steps.len());
    let verdicts: Verdicts =
        serde_json::from_value(serde_json::json!({"verdicts": []})).expect("verdicts fixture");
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "success",
        "verdict": "已完成",
        "root_one": "",
        "attrib": "none"
    }))
    .expect("attribution fixture");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "这一轮完成了吗".into(),
        force: true,
        id_kind: None,
    };

    let case_ = build_case(&doc, &doc.steps, &req, &verdicts, &attr, &index)
        .expect("case builds from a well-formed trajectory");

    let anchor = case_
        .nodes
        .iter()
        .find(|n| n.step == Some(2))
        .expect("the substantive answer is the outcome anchor");
    assert_eq!(anchor.kind, "good");
    assert_eq!(anchor.tag, "最终结论");
    assert!(
        case_.nodes.iter().all(|n| n.step != Some(3)),
        "the empty heartbeat must not become the conclusion"
    );
}

/// A trailing System step after the real answer must not become the outcome
/// anchor. It is not an agent delivery; the previous substantive agent step is.
#[test]
fn clean_round_ignores_a_trailing_system_step() {
    let mut doc = heartbeat_terminated_trajectory();
    doc.steps[2].source = StepSource::System;
    let index = grounding::evidence::build_index(&doc, 0..doc.steps.len());
    let verdicts: Verdicts =
        serde_json::from_value(serde_json::json!({"verdicts": []})).expect("verdicts fixture");
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "success",
        "verdict": "已完成",
        "root_one": "",
        "attrib": "none"
    }))
    .expect("attribution fixture");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "这一轮完成了吗".into(),
        force: true,
        id_kind: None,
    };

    let case_ = build_case(&doc, &doc.steps, &req, &verdicts, &attr, &index)
        .expect("case builds from a well-formed trajectory");

    let anchor = case_
        .nodes
        .iter()
        .find(|n| n.step == Some(2))
        .expect("the substantive answer is the outcome anchor");
    assert_eq!(anchor.kind, "good");
    assert!(
        case_.nodes.iter().all(|n| n.step != Some(3)),
        "the trailing System step must not become the conclusion"
    );
}

/// A round whose only agent step carries no message still needs an endpoint;
/// the delivery rule falls back to the last non-user step.
#[test]
fn empty_agent_only_round_still_anchors() {
    let mut doc = heartbeat_terminated_trajectory();
    doc.steps = vec![doc.steps[0].clone(), doc.steps[2].clone()];
    let index = grounding::evidence::build_index(&doc, 0..doc.steps.len());
    let verdicts: Verdicts =
        serde_json::from_value(serde_json::json!({"verdicts": []})).expect("verdicts fixture");
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "success",
        "verdict": "已完成",
        "root_one": "",
        "attrib": "none"
    }))
    .expect("attribution fixture");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "这一轮完成了吗".into(),
        force: true,
        id_kind: None,
    };

    let case_ = build_case(&doc, &doc.steps, &req, &verdicts, &attr, &index)
        .expect("case builds from a well-formed trajectory");

    assert!(
        case_.nodes.iter().any(|n| n.step == Some(3)),
        "the fallback must still anchor a round with no agent message"
    );
}

/// `serve --db` selects the GenAI database to serve. The causal resolver
/// receives that same path, but looked the trace id up in
/// `<dirname>/genai_events.db` — the default name — instead of the file the
/// server actually opened. A trace from a custom database therefore resolved
/// to nothing and the request fell through to a 404.
#[test]
fn trace_id_resolves_in_the_database_being_served() {
    let nonce = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .expect("system time should follow Unix epoch")
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "agentsight-causal-served-{}-{nonce}",
        std::process::id()
    ));
    std::fs::create_dir(&dir).expect("create served database directory");
    let path = dir.join("snapshot-2026.db");
    {
        let conn = rusqlite::Connection::open(&path).expect("create served database");
        conn.execute_batch("CREATE TABLE genai_events(trace_id TEXT, session_id TEXT)")
            .expect("create genai_events table");
        conn.execute(
            "INSERT INTO genai_events(trace_id, session_id) VALUES (?1, ?2)",
            ["trace-custom", "session-custom"],
        )
        .expect("insert trace mapping");
    }

    assert_eq!(
        resolve_to_session_id(&path, "trace-custom").as_deref(),
        Some("session-custom"),
        "the served database itself must answer the trace id"
    );

    let _ = std::fs::remove_dir_all(&dir);
}

#[test]
fn slice_round_ignores_mid_round_and_trailing_injected_user_steps() {
    use agentsight_atif::{ATIF_SCHEMA_VERSION, Agent};

    let step = |step_id: usize, source: StepSource, message: &str| Step {
        step_id,
        source,
        message: message.to_string(),
        timestamp: None,
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    };

    let doc = AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: "test".into(),
            version: "0".into(),
            model_name: None,
            tool_definitions: None,
            extra: None,
        },
        steps: vec![
            step(1, StepSource::User, "第一轮任务"),
            step(2, StepSource::Agent, "第一轮答复"),
            step(
                3,
                StepSource::User,
                "<system-reminder>ctx</system-reminder>\n第二轮任务",
            ),
            step(4, StepSource::Agent, "第二轮过程"),
            step(
                5,
                StepSource::User,
                "<system-reminder>file changed</system-reminder>",
            ),
            step(6, StepSource::Agent, "第二轮最终答复"),
            step(
                7,
                StepSource::User,
                "<command-message>clear</command-message>",
            ),
        ],
        session_id: None,
        trajectory_id: None,
        notes: None,
        final_metrics: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    };

    assert_eq!(slice_round(&doc, None), Ok(2..7));
    assert_eq!(slice_round(&doc, Some(0)), Ok(0..2));
    assert_eq!(slice_round(&doc, Some(1)), Ok(2..7));
    assert!(slice_round(&doc, Some(2)).is_err());
}

#[test]
fn extract_task_and_build_case_strip_system_context_and_ignore_trailing_injected_user() {
    let mut doc = partial_move_trajectory();
    let long_ctx = "x".repeat(500);
    doc.steps[0].message =
        format!("<system-reminder>{long_ctx}</system-reminder>\n把甲、乙、丙三个文件移到归档目录");
    doc.steps.push(Step {
        step_id: 3,
        source: StepSource::User,
        message: "<command-message>clear</command-message>".to_string(),
        timestamp: None,
        model_name: None,
        reasoning_effort: None,
        reasoning_content: None,
        tool_calls: None,
        observation: None,
        metrics: None,
        extra: None,
        llm_call_count: None,
        is_copied_context: None,
        message_is_content_parts: false,
    });

    assert_eq!(extract_task(&doc.steps), "把甲、乙、丙三个文件移到归档目录");

    let round = slice_round(&doc, None).expect("single genuine round");
    assert_eq!(round, 0..3);
    let steps = &doc.steps[round.clone()];
    let index = grounding::evidence::build_index(&doc, round);
    let verdicts: Verdicts =
        serde_json::from_value(serde_json::json!({"verdicts": []})).expect("verdicts fixture");
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "success",
        "verdict": "已完成",
        "root_one": "",
        "attrib": "none"
    }))
    .expect("attribution fixture");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "这一轮完成了吗".into(),
        force: true,
        id_kind: None,
    };

    let case_ = build_case(&doc, steps, &req, &verdicts, &attr, &index).expect("case builds");
    assert_eq!(case_.task, "把甲、乙、丙三个文件移到归档目录");

    let user_node = case_
        .nodes
        .iter()
        .find(|n| n.step == Some(1))
        .expect("genuine user step anchors the request");
    assert_eq!(user_node.kind, "user");
    assert!(user_node.plain.contains("把甲、乙、丙三个文件移到归档目录"));
    assert!(!user_node.plain.contains("<system-reminder>"));

    let outcome_node = case_
        .nodes
        .iter()
        .find(|n| n.step == Some(2))
        .expect("substantive agent step anchors the outcome");
    assert_eq!(outcome_node.kind, "good");
    assert_eq!(outcome_node.tag, "最终结论");
    assert!(
        case_.nodes.iter().all(|n| n.step != Some(3)),
        "trailing injected user step must not become a node"
    );

    let contra = case_.contra.expect("contra panel built");
    assert!(contra.saw.contains("把甲、乙、丙三个文件移到归档目录"));
    assert!(!contra.saw.contains("<system-reminder>"));
}

#[test]
fn injected_only_user_step_is_not_mistaken_for_task_or_contra_intent() {
    let mut doc = partial_move_trajectory();
    doc.steps[0].message = "<system-reminder>only context</system-reminder>".to_string();

    assert_eq!(extract_task(&doc.steps), "(未找到用户指令)");

    let index = grounding::evidence::build_index(&doc, 0..doc.steps.len());
    let verdicts: Verdicts =
        serde_json::from_value(serde_json::json!({"verdicts": []})).expect("verdicts fixture");
    let attr: Attribution = serde_json::from_value(serde_json::json!({
        "outcome": "success",
        "verdict": "已完成",
        "root_one": "",
        "attrib": "none"
    }))
    .expect("attribution fixture");
    let req = CausalRequest {
        session_id: "s".into(),
        round_index: None,
        complaint: "这一轮完成了吗".into(),
        force: true,
        id_kind: None,
    };

    let case_ = build_case(&doc, &doc.steps, &req, &verdicts, &attr, &index).expect("case builds");
    assert_eq!(case_.task, "(未找到用户指令)");
    assert!(case_.nodes.iter().all(|n| n.step != Some(1)));
    assert!(case_.contra.is_none());
}

#[test]
fn rendered_user_step_keeps_authored_request_after_long_context() {
    let mut doc = partial_move_trajectory();
    let step = &mut doc.steps[0];
    let prefix = format!("<system-reminder>{}</system-reminder>", "文".repeat(2100));
    step.message = format!("{prefix}\nExplain 这段日志");
    let steps = std::slice::from_ref(step);
    assert_eq!(extract_task(steps), "Explain 这段日志");
    assert!(render_steps(steps).starts_with("step1 [user] Explain 这段日志\n"));

    step.message = prefix.clone();
    let rendered = render_steps(std::slice::from_ref(step));
    assert!(rendered.contains(&truncate(&prefix, 2000)));

    step.message = "<system-reminder>short</system-reminder> request".to_string();
    assert!(render_steps(std::slice::from_ref(step)).contains(&step.message));

    step.message = format!("{prefix}{}", "问".repeat(2100));
    let rendered = render_steps(std::slice::from_ref(step));
    assert!(rendered.contains(&truncate(&"问".repeat(2100), 2000)));
}

#[test]
fn rendered_user_step_joins_authored_text_in_long_content_parts() {
    let mut doc = partial_move_trajectory();
    let step = &mut doc.steps[0];
    step.message_is_content_parts = true;
    step.message = serde_json::json!([
        {"type": "text", "text": format!("<system-reminder>{}</system-reminder>Explain", "文".repeat(2100))},
        {"type": "image", "url": "example.png"},
        {"type": "text", "text": "these logs"},
    ])
    .to_string();
    let steps = std::slice::from_ref(step);
    assert_eq!(extract_task(steps), "Explain\nthese logs");
    assert!(render_steps(steps).starts_with("step1 [user] Explain\nthese logs\n"));

    step.message = serde_json::json!([{"type": "image", "url": "a".repeat(2100)}]).to_string();
    let rendered = render_steps(std::slice::from_ref(step));
    assert!(rendered.contains(&truncate(&step.message, 2000)));
}

#[test]
fn probe_atif_column_handles_varchar_untyped_parent_session_id_and_collate_nocase() {
    let dir = tempfile::tempdir().unwrap();
    let db = dir.path().join("collected.db");
    let conn = rusqlite::Connection::open(&db).unwrap();
    conn.execute_batch(
        r#"CREATE TABLE archive(
               parent_session_id TEXT,
               session_id TEXT COLLATE NOCASE,
               payload VARCHAR(4096)
           );"#,
    )
    .unwrap();
    conn.execute(
        "INSERT INTO archive VALUES (?1, ?2, ?3)",
        rusqlite::params!["P", "C", probe_payload(None, "EXACT SESSION")],
    )
    .unwrap();

    // Parent column must not satisfy or block row ownership, and SQLite
    // COLLATE NOCASE must not match `"c"` against stored `"C"`.
    assert!(probe_atif_column(&db, "P").unwrap().is_none());
    assert!(probe_atif_column(&db, "c").unwrap().is_none());
    let doc = probe_atif_column(&db, "C").unwrap().unwrap();
    assert_eq!(extract_task(&doc.steps), "EXACT SESSION");

    // Untyped payload column with only relational parent_session_id: rely on
    // embedded ATIF `session_id` rather than trusting `parent_session_id`.
    conn.execute_batch(
        r#"DROP TABLE archive;
           CREATE TABLE child_runs(parent_session_id TEXT, payload);"#,
    )
    .unwrap();
    conn.execute(
        "INSERT INTO child_runs VALUES ('R', ?1), ('R', ?2)",
        rusqlite::params![
            probe_payload(None, "SESSIONLESS"),
            probe_payload(Some("child-1"), "CHILD SESSION"),
        ],
    )
    .unwrap();
    assert!(probe_atif_column(&db, "R").unwrap().is_none());
    let child_doc = probe_atif_column(&db, "child-1").unwrap().unwrap();
    assert_eq!(extract_task(&child_doc.steps), "CHILD SESSION");
}

#[actix_web::test]
async fn conversation_scope_ignores_pre_patch_conv_cache_and_skips_trajectory_store_open() {
    use actix_web::http::StatusCode;
    use actix_web::{App, test as awtest, web};
    use agentsight_trajectory_collector::{TrajectoryRecord, TrajectoryStore};

    let dir = tempfile::tempdir().unwrap();
    let conv_id = format!("conv-scope-{}", uuid::Uuid::new_v4());
    let genai_db = dir.path().join("genai_events.db");
    let genai_store = Arc::new(
        GenAISqliteStore::new_with_path(&genai_db, crate::config::PeriodicStoragePolicy::default())
            .unwrap(),
    );

    // Populate a whole-session trajectory with the same ID on disk so we verify
    // conversation scope neither falls back to it nor lazily opens `trajectories.db`.
    let traj_store = TrajectoryStore::new_with_path(&dir.path().join("trajectories.db")).unwrap();
    let mut session_doc = partial_move_trajectory();
    session_doc.session_id = Some(conv_id.clone());
    traj_store
        .upsert_trajectory(&TrajectoryRecord {
            session_id: conv_id.clone(),
            schema_version: session_doc.schema_version.clone(),
            agent_name: "fixture".into(),
            model_name: None,
            num_steps: session_doc.steps.len() as i64,
            total_prompt_tokens: None,
            total_completion_tokens: None,
            start_time: None,
            end_time: None,
            first_user_message: None,
            last_user_message: None,
            atif_json: serde_json::to_string(&session_doc).unwrap(),
            project: "fixture".into(),
            source: "fixture".into(),
            is_subagent: false,
            file_path: String::new(),
            file_size: 0,
            file_mtime_ns: 0,
        })
        .unwrap();
    drop(traj_store);

    let endpoint = responding_llm_sequence(vec![
        combined_response(),
        attribution_response("已把甲和乙移到归档目录"),
    ]);
    std::fs::write(
        dir.path().join("optimization_config.json"),
        serde_json::json!({
            "base_url": endpoint,
            "api_key": "fixture-key",
            "model": "test-model",
        })
        .to_string(),
    )
    .unwrap();

    let causal_store = Arc::new(causal_store::CausalCaseStore::open_private(dir.path()).unwrap());
    let pre_patch_key = format!("conv:{conv_id}");
    let mut pre_patch_case = failing_case();
    pre_patch_case.task = "PRE-PATCH SESSION CASE".into();
    let pre_patch_json = serde_json::to_string(&pre_patch_case).unwrap();
    causal_cache().lock().unwrap().insert(
        (pre_patch_key.clone(), None),
        CausalCacheEntry {
            complaint: "请核对结果".into(),
            source_hash: None,
            case: pre_patch_case,
            last_used: 1,
        },
    );
    causal_store
        .put(
            causal_store::CaseKey {
                session_key: &pre_patch_key,
                round: None,
                complaint: "请核对结果",
            },
            &pre_patch_json,
        )
        .unwrap();

    let mut state = test_app_state().into_inner();
    let state_mut = Arc::get_mut(&mut state).unwrap();
    state_mut.storage_path = genai_db.clone();
    state_mut.genai_store = Some(Arc::clone(&genai_store));
    state_mut.causal_store = Some(causal_store);
    state_mut.optimize = Some(crate::server::optimize::OptimizeState::init(
        dir.path(),
        None,
    ));
    let state = web::Data::from(state);

    let app = awtest::init_service(
        App::new()
            .app_data(state.clone())
            .service(run_causal_attribution),
    )
    .await;

    let req = || {
        awtest::TestRequest::post()
            .uri("/causal-attribution")
            .set_json(serde_json::json!({
                "session_id": conv_id,
                "id_kind": "conversation",
                "complaint": "请核对结果",
            }))
            .to_request()
    };

    // 1. Without live conversation events, pre-patch `conv:` cache entries must
    // be ignored (404) and `trajectories.db` must remain unopened.
    let resp = awtest::call_service(&app, req()).await;
    assert_eq!(resp.status(), StatusCode::NOT_FOUND);
    assert!(
        state.trajectory_store.read().unwrap().is_none(),
        "conversation scope must never lazily open trajectories.db"
    );

    // 2. Write a live conversation event into GenAISqliteStore -> 200 & persists
    // under `conv:v2:`.
    let mut call = crate::genai::semantic::LLMCall::new(
        "conv-call-1".into(),
        1_700_000_000_000_000_000,
        "openai".into(),
        "gpt-4".into(),
        crate::genai::semantic::LLMRequest {
            messages: vec![crate::genai::semantic::InputMessage {
                role: "user".into(),
                parts: vec![crate::genai::semantic::MessagePart::Text {
                    content: "把甲、乙、丙三个文件移到归档目录".into(),
                }],
                name: None,
            }],
            temperature: None,
            max_tokens: None,
            frequency_penalty: None,
            presence_penalty: None,
            top_p: None,
            top_k: None,
            seed: None,
            stop_sequences: None,
            stream: false,
            tools: None,
            raw_body: None,
        },
        42,
        "test-agent".into(),
    );
    call.set_response(
        crate::genai::semantic::LLMResponse {
            messages: vec![crate::genai::semantic::OutputMessage {
                role: "assistant".into(),
                parts: vec![crate::genai::semantic::MessagePart::Text {
                    content: "已把甲和乙移到归档目录；丙在源目录里不存在，无法移动，请确认文件名。"
                        .into(),
                }],
                name: None,
                finish_reason: Some("stop".into()),
            }],
            streamed: false,
            raw_body: None,
        },
        1_700_000_001_000_000_000,
    );
    call.metadata
        .insert("conversation_id".into(), conv_id.clone());
    call.metadata
        .insert("session_id".into(), format!("sess-for-{conv_id}"));
    crate::genai::exporter::GenAIExporter::export(
        genai_store.as_ref(),
        &[crate::genai::semantic::GenAISemanticEvent::LLMCall(call)],
    );
    genai_store.flush();

    let live: serde_json::Value = awtest::call_and_read_body_json(&app, req()).await;
    assert_eq!(live["cached"], false, "{live}");
    assert_eq!(live["case"]["task"], "把甲、乙、丙三个文件移到归档目录");
    assert!(state.trajectory_store.read().unwrap().is_none());

    // 3. After conversation events are purged, verified `conv:v2:` remains
    // reusable from both memory and durable `causal.db`.
    state_mut_drop_conv_events(&genai_db);
    let mem_retained: serde_json::Value = awtest::call_and_read_body_json(&app, req()).await;
    assert_eq!(mem_retained["cached"], true, "{mem_retained}");
    assert_eq!(mem_retained["case"], live["case"]);

    causal_cache()
        .lock()
        .unwrap()
        .remove(&(format!("conv:v2:{conv_id}"), None));
    let disk_retained: serde_json::Value = awtest::call_and_read_body_json(&app, req()).await;
    assert_eq!(disk_retained["cached"], true, "{disk_retained}");
    assert_eq!(disk_retained["case"], live["case"]);
}

fn state_mut_drop_conv_events(genai_db: &std::path::Path) {
    let conn = rusqlite::Connection::open(genai_db).unwrap();
    conn.execute_batch("DELETE FROM genai_events;").unwrap();
}

#[actix_web::test]
async fn load_trajectory_falls_through_corrupt_source_and_surfaces_hard_failure_as_500() {
    use actix_web::http::StatusCode;
    use actix_web::{App, test as awtest, web};
    use agentsight_trajectory_collector::{TrajectoryRecord, TrajectoryStore};

    // Part A: malformed ATIF in `TrajectoryStore` must fall through to a valid
    // sibling `collected.db`.
    let dir = tempfile::tempdir().unwrap();
    let session = format!("corrupt-fallback-{}", uuid::Uuid::new_v4());
    let genai_db = dir.path().join("genai_events.db");
    let traj_store =
        Arc::new(TrajectoryStore::new_with_path(&dir.path().join("trajectories.db")).unwrap());
    traj_store
        .upsert_trajectory(&TrajectoryRecord {
            session_id: session.clone(),
            schema_version: "ATIF-v1.7".into(),
            agent_name: "fixture".into(),
            model_name: None,
            num_steps: 1,
            total_prompt_tokens: None,
            total_completion_tokens: None,
            start_time: None,
            end_time: None,
            first_user_message: None,
            last_user_message: None,
            atif_json: "{".into(),
            project: "fixture".into(),
            source: "fixture".into(),
            is_subagent: false,
            file_path: String::new(),
            file_size: 0,
            file_mtime_ns: 0,
        })
        .unwrap();

    let collected = rusqlite::Connection::open(dir.path().join("collected.db")).unwrap();
    collected
        .execute_batch("CREATE TABLE backup_runs(session_id TEXT, payload TEXT);")
        .unwrap();
    collected
        .execute(
            "INSERT INTO backup_runs VALUES (?1, ?2)",
            rusqlite::params![
                &session,
                serde_json::to_string(&partial_move_trajectory()).unwrap()
            ],
        )
        .unwrap();
    drop(collected);

    let loaded = load_trajectory(
        &genai_db,
        &session,
        None,
        Some(&traj_store),
        Some("session"),
    )
    .expect("valid collected.db must rescue malformed trajectories.db row");
    assert_eq!(
        extract_task(&loaded.steps),
        "把甲、乙、丙三个文件移到归档目录"
    );

    // Part B: when every source fails to read (corrupt collected.db and no valid
    // fallback), HTTP must return 500 without serving stale cached cases.
    let err_dir = tempfile::tempdir().unwrap();
    let err_session = format!("hard-err-{}", uuid::Uuid::new_v4());
    std::fs::write(err_dir.path().join("collected.db"), b"not sqlite bytes").unwrap();

    let endpoint = responding_llm_sequence(vec![combined_response()]);
    std::fs::write(
        err_dir.path().join("optimization_config.json"),
        serde_json::json!({
            "base_url": endpoint,
            "api_key": "fixture-key",
            "model": "test-model",
        })
        .to_string(),
    )
    .unwrap();
    let causal_store =
        Arc::new(causal_store::CausalCaseStore::open_private(err_dir.path()).unwrap());
    let stale_key = format!("sess:{err_session}");
    let mut stale_case = failing_case();
    stale_case.task = "STALE TASK".into();
    let stale_json = serde_json::to_string(&stale_case).unwrap();
    causal_cache().lock().unwrap().insert(
        (stale_key.clone(), None),
        CausalCacheEntry {
            complaint: "请核对结果".into(),
            source_hash: None,
            case: stale_case,
            last_used: 1,
        },
    );
    causal_store
        .put(
            causal_store::CaseKey {
                session_key: &stale_key,
                round: None,
                complaint: "请核对结果",
            },
            &stale_json,
        )
        .unwrap();

    let mut state = test_app_state().into_inner();
    let state_mut = Arc::get_mut(&mut state).unwrap();
    state_mut.storage_path = err_dir.path().join("genai_events.db");
    state_mut.causal_store = Some(causal_store);
    state_mut.optimize = Some(crate::server::optimize::OptimizeState::init(
        err_dir.path(),
        None,
    ));
    let app = awtest::init_service(
        App::new()
            .app_data(web::Data::from(state))
            .service(run_causal_attribution),
    )
    .await;

    let resp = awtest::call_service(
        &app,
        awtest::TestRequest::post()
            .uri("/causal-attribution")
            .set_json(serde_json::json!({
                "session_id": err_session,
                "id_kind": "session",
                "complaint": "请核对结果",
            }))
            .to_request(),
    )
    .await;
    assert_eq!(resp.status(), StatusCode::INTERNAL_SERVER_ERROR);
    let body: serde_json::Value = awtest::read_body_json(resp).await;
    assert_eq!(body["error"], "trajectory_load_failed");
}

#[test]
fn restored_case_respects_source_state_and_probe_skips_broken_tables() {
    let persisted = cache_source::persisted_case(&failing_case(), Some("h1")).unwrap();
    let parse_persisted = || serde_json::from_str::<serde_json::Value>(&persisted).unwrap();
    assert!(
        cache_source::restored_case(
            parse_persisted(),
            cache_source::SourceState::Loaded(Some("h1"))
        )
        .is_some()
    );
    assert!(
        cache_source::restored_case(
            parse_persisted(),
            cache_source::SourceState::Loaded(Some("other"))
        )
        .is_none()
    );
    assert!(
        cache_source::restored_case(parse_persisted(), cache_source::SourceState::Loaded(None))
            .is_none()
    );
    assert!(
        cache_source::restored_case(
            parse_persisted(),
            cache_source::SourceState::ConfirmedMissing
        )
        .is_some()
    );
    assert!(
        cache_source::restored_case(parse_persisted(), cache_source::SourceState::LoadFailed)
            .is_none()
    );

    let legacy = || serde_json::to_value(failing_case()).unwrap();
    assert!(
        cache_source::restored_case(legacy(), cache_source::SourceState::ConfirmedMissing)
            .is_some()
    );
    assert!(
        cache_source::restored_case(legacy(), cache_source::SourceState::Loaded(Some("h1")))
            .is_none()
    );
    assert!(cache_source::restored_case(legacy(), cache_source::SourceState::LoadFailed).is_none());

    let dir = tempfile::tempdir().unwrap();
    let genai_db = dir.path().join("genai_events.db");
    let conn = rusqlite::Connection::open(dir.path().join("collected.db")).unwrap();
    conn.execute_batch(
        "CREATE TABLE a_broken(session_id TEXT, payload TEXT);
         CREATE TABLE z_valid(session_id TEXT, payload TEXT);",
    )
    .unwrap();
    conn.execute(
        "INSERT INTO z_valid VALUES ('C', ?1)",
        [probe_payload(Some("C"), "SURVIVING TASK")],
    )
    .unwrap();
    conn.set_db_config(rusqlite::config::DbConfig::SQLITE_DBCONFIG_DEFENSIVE, false)
        .unwrap();
    conn.execute_batch(
        "PRAGMA writable_schema = ON;
         UPDATE sqlite_master
         SET sql = 'CREATE TABLE a_broken(session_id TEXT COLLATE MISSING_COLL, payload TEXT)'
         WHERE name = 'a_broken';
         PRAGMA writable_schema = RESET;",
    )
    .unwrap();
    drop(conn);

    let ok = load_trajectory(&genai_db, "C", None, None, Some("session")).unwrap();
    assert_eq!(extract_task(&ok.steps), "SURVIVING TASK");

    match load_trajectory(&genai_db, "absent", None, None, Some("session")) {
        Err(LoadError::Failed(msg)) => assert!(msg.contains("a_broken"), "{msg}"),
        other => panic!("expected LoadError::Failed for broken table, got {other:?}"),
    }
}
