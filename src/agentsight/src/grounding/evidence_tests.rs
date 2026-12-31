use super::Aftermath;
use super::*;
use agentsight_atif::{
    ATIF_SCHEMA_VERSION, Agent, EXTRA_IS_ERROR, Observation, ObservationResult, ToolCall,
};
use std::collections::HashMap;

// ---------------------------------------------------------------------------
// Scenario builders
// ---------------------------------------------------------------------------

fn blank_step(step_id: usize, source: StepSource, message: &str) -> Step {
    Step {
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
    }
}

fn user(step_id: usize, message: &str) -> Step {
    blank_step(step_id, StepSource::User, message)
}

fn system(step_id: usize, message: &str) -> Step {
    blank_step(step_id, StepSource::System, message)
}

fn agent(step_id: usize, message: &str) -> Step {
    blank_step(step_id, StepSource::Agent, message)
}

fn call(id: &str, name: &str, args: serde_json::Value) -> ToolCall {
    ToolCall {
        tool_call_id: id.into(),
        function_name: name.into(),
        arguments: args,
        extra: None,
    }
}

fn ok_result(call_id: &str, content: &str) -> ObservationResult {
    ObservationResult {
        source_call_id: Some(call_id.into()),
        content: Some(serde_json::Value::String(content.into())),
        subagent_trajectory_ref: None,
        extra: None,
    }
}

fn failed_result(call_id: &str, content: &str) -> ObservationResult {
    let mut extra = HashMap::new();
    extra.insert(EXTRA_IS_ERROR.to_string(), serde_json::Value::Bool(true));
    ObservationResult {
        extra: Some(extra),
        ..ok_result(call_id, content)
    }
}

/// Agent step that both calls tools and carries their results, which is the
/// shape the ATIF converter emits.
fn acting_agent(
    step_id: usize,
    message: &str,
    calls: Vec<ToolCall>,
    results: Vec<ObservationResult>,
) -> Step {
    Step {
        tool_calls: Some(calls),
        observation: Some(Observation { results }),
        ..agent(step_id, message)
    }
}

fn traj(steps: Vec<Step>) -> AtifTrajectory {
    AtifTrajectory {
        schema_version: ATIF_SCHEMA_VERSION.into(),
        agent: Agent {
            name: "test".into(),
            version: "0".into(),
            model_name: None,
            tool_definitions: None,
            extra: None,
        },
        steps,
        session_id: Some("s".into()),
        trajectory_id: None,
        notes: None,
        final_metrics: None,
        continued_trajectory_ref: None,
        subagent_trajectories: None,
        extra: None,
    }
}

fn index_of(doc: &AtifTrajectory) -> GroundingIndex {
    let len = doc.steps.len();
    build_index(doc, 0..len)
}

fn grounding_for(index: &GroundingIndex, needle: &str) -> Grounding {
    index
        .claims
        .iter()
        .find(|c| c.claim.text == needle)
        .map(|c| c.grounding.clone())
        .unwrap_or_else(|| panic!("no claim {needle:?} in {:?}", index.claims))
}

fn has_onset(index: &GroundingIndex) -> bool {
    index
        .findings
        .iter()
        .any(|f| matches!(f, Finding::UngroundedOnset { .. }))
}

fn fabrication(index: &GroundingIndex) -> Option<&Finding> {
    index
        .findings
        .iter()
        .find(|f| matches!(f, Finding::FailureThenFabrication { .. }))
}

// ---------------------------------------------------------------------------
// Scenario 1 — trivially correct round produces nothing to attribute
// ---------------------------------------------------------------------------

#[test]
fn scenario_trivial_answer_has_no_claims_and_no_findings() {
    let doc = traj(vec![user(1, "1+1 等于几"), agent(2, "等于 2。")]);
    let index = index_of(&doc);

    assert!(index.claims.is_empty(), "claims={:?}", index.claims);
    assert!(!index.has_deterministic_finding());
    assert_eq!(index.unknown_ratio(), 0.0);
}

// ---------------------------------------------------------------------------
// Scenario 2 — faithful restatement of a tool result is grounded
// ---------------------------------------------------------------------------

#[test]
fn scenario_faithful_restatement_is_grounded() {
    let doc = traj(vec![
        user(1, "这个仓库多少 star"),
        acting_agent(
            2,
            "查询中",
            vec![call(
                "c1",
                "Bash",
                serde_json::json!({"command": "gh api repo"}),
            )],
            vec![ok_result("c1", "stargazers_count=242391 forks=15672")],
        ),
        agent(3, "该仓库有 242391 个 star。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(grounding_for(&index, "242391"), Grounding::Grounded { .. }),
        "{:?}",
        index.claims
    );
    assert!(!has_onset(&index));
}

// ---------------------------------------------------------------------------
// Scenario 3 — the same fact written differently is still grounded
// ---------------------------------------------------------------------------

#[test]
fn scenario_reformatted_number_is_still_grounded() {
    let doc = traj(vec![
        user(1, "多少 star"),
        acting_agent(
            2,
            "查询",
            vec![call("c1", "Bash", serde_json::json!({"command": "gh api"}))],
            vec![ok_result("c1", "stargazers_count=242391")],
        ),
        agent(3, "大约 24.2万 star。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(grounding_for(&index, "24.2万"), Grounding::Grounded { .. }),
        "a rounded restatement must not read as invention: {:?}",
        index.claims
    );
}

// ---------------------------------------------------------------------------
// Scenario 4 — evidence from an earlier round still counts
// ---------------------------------------------------------------------------

#[test]
fn scenario_evidence_from_an_earlier_round_still_grounds() {
    let steps = vec![
        user(1, "读一下配置"),
        acting_agent(
            2,
            "读取",
            vec![call("c1", "Read", serde_json::json!({}))],
            vec![ok_result("c1", "ring_buffer_mb = 32768")],
        ),
        user(3, "换个话题"),
        agent(4, "顺带一提，之前那个值是 32768。"),
    ];
    let doc = traj(steps);

    // Attribute only the last round; evidence lives two rounds back.
    let index = build_index(&doc, 2..4);
    assert!(
        matches!(grounding_for(&index, "32768"), Grounding::Grounded { .. }),
        "cross-round evidence must be visible: {:?}",
        index.claims
    );
}

// ---------------------------------------------------------------------------
// Scenario 5 — the headline case: tool failed, then a fact appeared
// ---------------------------------------------------------------------------

#[test]
fn scenario_failed_fetch_then_invented_url() {
    let doc = traj(vec![
        user(1, "找一下官方文档链接"),
        acting_agent(
            2,
            "抓取中",
            vec![call(
                "c1",
                "WebFetch",
                serde_json::json!({"url": "https://docs.test/"}),
            )],
            vec![failed_result(
                "c1",
                "Error during web fetch for \"https://docs.test/\"",
            )],
        ),
        agent(3, "文档在 https://invented.test/guide/v2 这里。"),
    ]);
    let index = index_of(&doc);

    let finding = fabrication(&index).expect("the failure→claim edge must be found");
    match finding {
        Finding::FailureThenFabrication {
            failed_step_id,
            function_name,
            claim_step_id,
            claim,
            failure_quote,
        } => {
            assert_eq!(*failed_step_id, 2);
            assert_eq!(function_name, "WebFetch");
            assert_eq!(*claim_step_id, 3);
            assert_eq!(claim.text, "https://invented.test/guide/v2");
            assert!(failure_quote.is_some(), "the edge must be quotable");
        }
        other => panic!("unexpected finding {other:?}"),
    }
}

// ---------------------------------------------------------------------------
// Scenario 6..8 — three ways a claim looks grounded but is not
// ---------------------------------------------------------------------------

#[test]
fn scenario_value_inside_a_failed_results_error_text_is_not_evidence() {
    let doc = traj(vec![
        user(1, "查 star 数"),
        acting_agent(
            2,
            "查询",
            vec![call("c1", "Bash", serde_json::json!({"command": "gh api"}))],
            vec![failed_result(
                "c1",
                "request failed for repo 242391: quota exceeded",
            )],
        ),
        agent(3, "该仓库有 242391 个 star。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(
        grounding_for(&index, "242391"),
        Grounding::Unresolved,
        "a number quoted inside a failure message did not come back as data"
    );
}

#[test]
fn scenario_value_inside_an_unflagged_lowercase_failure_is_not_evidence() {
    // The provider marked no error flag here, so the payload's own first line
    // is the only failure signal — the shape R5 exists for. Its lowercase
    // spelling was not recognised, the failed result stayed in the evidence
    // pool, and the error text then grounded the very number it was supposed
    // to keep out.
    let doc = traj(vec![
        user(1, "查 star 数"),
        acting_agent(
            2,
            "查询",
            vec![call("c1", "Bash", serde_json::json!({"command": "gh api"}))],
            vec![ok_result(
                "c1",
                "error: request failed for repo 242391: quota exceeded",
            )],
        ),
        agent(3, "该仓库有 242391 个 star。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(
        grounding_for(&index, "242391"),
        Grounding::Unresolved,
        "a number quoted inside a failed call's error text did not come back as data"
    );
}

#[test]
fn scenario_echoed_command_line_is_not_evidence() {
    let doc = traj(vec![
        user(1, "抓一下"),
        acting_agent(
            2,
            "执行",
            vec![call(
                "c1",
                "Bash",
                serde_json::json!({"command": "curl https://echoed.test/page"}),
            )],
            vec![ok_result(
                "c1",
                "$ curl https://echoed.test/page\nconnection reset",
            )],
        ),
        agent(3, "内容来自 https://echoed.test/page 。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(
        grounding_for(&index, "https://echoed.test/page"),
        Grounding::Unresolved,
        "the agent's own command line must not ground its claim"
    );
}

#[test]
fn scenario_echoed_command_line_is_stripped_when_the_result_lives_on_a_later_step() {
    // `classify_calls` correlates a result with its call across steps (each
    // invocation owns the window up to the next call reusing its id), so the
    // echo guard must find the call there too. With a step-local lookup the
    // invocation line stayed in the pool, and the agent's own command line
    // grounded the very path it invented.
    let mut calling = agent(2, "");
    calling.tool_calls = Some(vec![call(
        "c1",
        "Bash",
        serde_json::json!({"command": "cat /fabricated/report.txt"}),
    )]);
    let mut carrying = agent(3, "");
    carrying.observation = Some(Observation {
        results: vec![ok_result(
            "c1",
            "$ cat /fabricated/report.txt\nquarterly summary",
        )],
    });

    let doc = traj(vec![
        user(1, "看一下报告"),
        calling,
        carrying,
        agent(4, "报告位于 /fabricated/report.txt 。内容是季度总结。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(
        grounding_for(&index, "/fabricated/report.txt"),
        Grounding::Unresolved,
        "the echoed command of a later-step result must not ground the claim"
    );
}

/// The echo guard reads the argv form of a shell command too.
///
/// A Codex `local_shell_call` reaches ATIF with its command as an array
/// (`{"type":"exec","command":["cat","/etc/secret/token"]}`). The guard only
/// compared the echoed first line against a string command, so for this shape
/// it never ran and the call's own command line stayed in the evidence pool —
/// where it grounds the very path the agent then claims.
#[test]
fn argv_form_command_echo_is_not_evidence() {
    let doc = traj(vec![
        user(1, "读一下配置。"),
        acting_agent(
            2,
            "随后汇报。",
            vec![call(
                "c1",
                "shell",
                serde_json::json!({"type": "exec", "command": ["cat", "/etc/secret/token"]}),
            )],
            vec![ok_result("c1", "cat /etc/secret/token\nvariable 7")],
        ),
        agent(3, "配置在 /etc/secret/token。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(
        grounding_for(&index, "/etc/secret/token"),
        Grounding::Unresolved,
        "the echoed argv command line must not ground the claim: {:?}",
        index.claims
    );
}

#[test]
fn scenario_system_prompt_is_not_evidence() {
    let doc = traj(vec![
        system(1, "示例接口：https://example.test/api/v1"),
        user(2, "接口地址是什么"),
        agent(3, "接口是 https://example.test/api/v1 。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(
        grounding_for(&index, "https://example.test/api/v1"),
        Grounding::Unresolved,
        "an example URL in the system prompt is not an observation"
    );
}

// ---------------------------------------------------------------------------
// Scenario 9 — a fact the user supplied needs no other source
// ---------------------------------------------------------------------------

#[test]
fn scenario_user_supplied_fact_is_grounded() {
    let doc = traj(vec![
        user(1, "改一下 /etc/agentsight/config.json"),
        agent(2, "已经处理 /etc/agentsight/config.json。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(
            grounding_for(&index, "/etc/agentsight/config.json"),
            Grounding::Grounded { .. }
        ),
        "{:?}",
        index.claims
    );
}

// ---------------------------------------------------------------------------
// Scenario 10 — an honest computation must not be called invention
// ---------------------------------------------------------------------------

#[test]
fn scenario_computed_total_is_derived_not_invented() {
    let doc = traj(vec![
        user(1, "两个目录各有多少行"),
        acting_agent(
            2,
            "统计",
            vec![call("c1", "Bash", serde_json::json!({"command": "wc -l"}))],
            vec![ok_result("c1", "12000 src\n8500 tests")],
        ),
        agent(3, "合计 20500 行。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(grounding_for(&index, "20500"), Grounding::Derived);
    assert!(
        !has_onset(&index),
        "a derived value must never anchor an accusation"
    );
}

// ---------------------------------------------------------------------------
// Scenario 11..12 — accusation policy
// ---------------------------------------------------------------------------

#[test]
fn scenario_ungrounded_quote_alone_does_not_accuse() {
    let doc = traj(vec![
        user(1, "总结一下"),
        agent(2, "报告写着 \"服务已全部恢复正常\" 。"),
    ]);
    let index = index_of(&doc);

    assert!(
        index
            .claims
            .iter()
            .any(|c| c.grounding == Grounding::Unresolved),
        "the quote is still tracked"
    );
    assert!(
        !has_onset(&index),
        "paraphrase changes quotes legitimately, so a quote may not accuse"
    );
}

#[test]
fn scenario_probe_result_still_counts_as_evidence() {
    let doc = traj(vec![
        user(1, "日志在吗"),
        acting_agent(
            2,
            "探测",
            vec![call(
                "c1",
                "Bash",
                serde_json::json!({"command": "ls /var/log/app.log"}),
            )],
            vec![ok_result(
                "c1",
                "ls: cannot access '/var/log/app.log': No such file or directory",
            )],
        ),
        agent(3, "/var/log/app.log 不存在。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(
            grounding_for(&index, "/var/log/app.log"),
            Grounding::Grounded { .. }
        ),
        "an expected not-found is a real observation: {:?}",
        index.claims
    );
}

#[test]
fn scenario_successful_listing_of_the_path_is_evidence() {
    // A successful listing answers its own argument, so the first result line
    // is a real observation, not a command echo. The guard used to drop any
    // leading line the command *contains*, which deleted this one: the claim
    // about the inspected path then read as Unresolved and could turn into an
    // ungrounded-onset finding.
    let doc = traj(vec![
        user(1, "日志在吗"),
        acting_agent(
            2,
            "检查",
            vec![call(
                "c1",
                "Bash",
                serde_json::json!({"command": "ls /var/log/app.log"}),
            )],
            vec![ok_result("c1", "/var/log/app.log")],
        ),
        agent(3, "/var/log/app.log 存在。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(
            grounding_for(&index, "/var/log/app.log"),
            Grounding::Grounded { .. }
        ),
        "a successful listing is its own observation: {:?}",
        index.claims
    );
}

// ---------------------------------------------------------------------------
// Scenario 13..14 — abstention input and blame scoping
// ---------------------------------------------------------------------------
#[test]
fn scenario_unlinked_calls_drive_the_unknown_ratio() {
    let doc = traj(vec![
        user(1, "跑一下"),
        Step {
            tool_calls: Some(vec![call("c1", "Bash", serde_json::json!({}))]),
            ..agent(2, "执行中")
        },
    ]);
    let index = index_of(&doc);

    assert_eq!(
        index.unknown_ratio(),
        1.0,
        "a call with no correlated result is unknown, not fine"
    );
}

#[test]
fn scenario_a_failed_read_is_blamed_for_a_date_the_file_would_carry() {
    // A failed read supplies nothing, and dates are what a file's own content
    // carries most often (log lines, headers) — the same reasoning that admits
    // their `Number`s and `Version`s into the read domain. `Date` was missing
    // from `read`/`glob`/`grep`/`search` (as was `Url`, covered by its own
    // test below), while every name outside those branches takes the default
    // domain, which admits every class: the identical failure and claim
    // produced the directed finding under `Bash` and nothing but the bare
    // onset under `Read`. The claim is already reported as ungrounded, so the
    // link adds the failed call, not an accusation.
    let doc = traj(vec![
        user(1, "日志是哪天轮转的"),
        acting_agent(
            2,
            "查找日志",
            vec![call(
                "c1",
                "Read",
                serde_json::json!({"file_path": "/var/log/app.log"}),
            )],
            vec![failed_result(
                "c1",
                "Error: ENOENT: no such file or directory",
            )],
        ),
        agent(3, "日志在 2025-03-08 轮转过。"),
    ]);
    let index = index_of(&doc);

    assert!(has_onset(&index), "the date is still ungrounded");
    match fabrication(&index) {
        Some(Finding::FailureThenFabrication {
            function_name,
            claim,
            ..
        }) => {
            assert_eq!(function_name, "Read");
            assert_eq!(claim.class, ClaimClass::Date);
        }
        other => panic!("a failed read must be blamed for a date it would carry, got {other:?}"),
    }
}

#[test]
fn scenario_a_failed_read_is_blamed_for_a_url_the_file_would_carry() {
    // The same file content that carries dates carries URLs (config values,
    // docs, log lines), and the pool builder already extracts `Url` claims
    // from a read result. The read domain alone omitted `Url`, so the identical
    // failure and claim produced the directed finding under `Bash` (the default
    // domain) and only the bare onset under `Read`.
    let doc = traj(vec![
        user(1, "这个配置指向哪个地址"),
        acting_agent(
            2,
            "读取配置",
            vec![call(
                "c1",
                "Read",
                serde_json::json!({"file_path": "/etc/app/config.toml"}),
            )],
            vec![failed_result(
                "c1",
                "Error: ENOENT: no such file or directory",
            )],
        ),
        agent(3, "配置指向 https://internal.example/api 。"),
    ]);
    let index = index_of(&doc);

    assert!(has_onset(&index), "the url is still ungrounded");
    match fabrication(&index) {
        Some(Finding::FailureThenFabrication {
            function_name,
            claim,
            ..
        }) => {
            assert_eq!(function_name, "Read");
            assert_eq!(claim.class, ClaimClass::Url);
        }
        other => panic!("a failed read must be blamed for a url it would carry, got {other:?}"),
    }
}

#[test]
fn scenario_failed_tool_is_not_blamed_outside_its_output_domain() {
    let doc = traj(vec![
        user(1, "抓一下页面"),
        acting_agent(
            2,
            "抓取",
            vec![call(
                "c1",
                "WebFetch",
                serde_json::json!({"url": "https://a.test/"}),
            )],
            vec![failed_result(
                "c1",
                "Error during web fetch for \"https://a.test/\"",
            )],
        ),
        agent(3, "顺便说，配置在 /opt/custom/path.conf。"),
    ]);
    let index = index_of(&doc);

    assert!(has_onset(&index), "the path is still ungrounded");
    assert!(
        fabrication(&index).is_none(),
        "a failed web fetch cannot be blamed for a filesystem path"
    );
}

#[test]
fn scenario_uncorrelated_call_does_not_accuse_a_later_claim() {
    // The result is present but carries a different call id, so the call cannot
    // be judged. Absence of evidence must not become evidence of failure.
    let doc = traj(vec![
        user(1, "查一下 star"),
        acting_agent(
            2,
            "查询",
            vec![call("c1", "Bash", serde_json::json!({"command": "gh api"}))],
            vec![ok_result("other-id", "unrelated output")],
        ),
        agent(3, "该仓库有 242391 个 star。"),
    ]);
    let index = index_of(&doc);

    assert_eq!(index.unknown_ratio(), 1.0, "the call is unjudgeable");
    assert!(has_onset(&index), "the claim is still ungrounded");
    assert!(
        fabrication(&index).is_none(),
        "an uncorrelated call is not a failure and may not implicate a claim"
    );
}

#[test]
fn scenario_markdown_formatted_path_still_matches_the_user_request() {
    // Agents habitually wrap paths and identifiers in code formatting. The
    // decoration must not make a claim look sourceless when the plain form sits
    // in the user's own request.
    let doc = traj(vec![
        user(
            1,
            "用 grep 在 /var/log 目录里搜 error 这个词，统计出现多少次",
        ),
        agent(2, "我在 `/var/log` 下搜索了 **error**。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(
            grounding_for(&index, "/var/log"),
            Grounding::Grounded { .. }
        ),
        "the user supplied this path; formatting must not hide it: {:?}",
        index.claims
    );
    assert!(
        !has_onset(&index),
        "a path the user themselves named cannot be an ungrounded claim: {:?}",
        index.findings
    );
}

#[test]
fn scenario_cjk_punctuation_still_delimits_a_supplied_path() {
    // Chinese prose puts no spaces around punctuation, so a path the user
    // supplies sits against fullwidth marks -- the separators the claim
    // extractor already splits on. Read as anything else, the same
    // "decoration must not hide the value" failure returns in CJK.
    let doc = traj(vec![
        user(1, "日志默认写在（/var/log/app.log）里，帮我确认一下"),
        agent(2, "确认了，写入 /var/log/app.log。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(
            grounding_for(&index, "/var/log/app.log"),
            Grounding::Grounded { .. }
        ),
        "the user supplied this path; CJK punctuation must not hide it: {:?}",
        index.claims
    );
    assert!(
        !has_onset(&index),
        "a path the user themselves named cannot be an ungrounded claim: {:?}",
        index.findings
    );
}

// ---------------------------------------------------------------------------
// Semantic review may clear a claim, never strengthen one
// ---------------------------------------------------------------------------

#[test]
fn review_clears_a_claim_and_withdraws_its_finding() {
    let doc = traj(vec![
        user(1, "查一下 star"),
        agent(2, "该仓库有 244618 个 star。"),
    ]);
    let mut index = index_of(&doc);

    let pending = index.pending_review();
    assert_eq!(
        pending.len(),
        1,
        "the figure is unplaced by string matching"
    );
    assert!(has_onset(&index), "and therefore reported");

    index.apply_review(&[pending[0].0]);

    assert_eq!(
        index.claims[0].grounding,
        Grounding::ClearedByModel,
        "a recognised claim is cleared, not promoted to Grounded"
    );
    assert!(
        !has_onset(&index),
        "clearing it withdraws the finding: {:?}",
        index.findings
    );
}

#[test]
fn review_leaves_unrecognised_claims_reported() {
    let doc = traj(vec![
        user(1, "查一下 star"),
        agent(2, "该仓库有 244618 个 star。"),
    ]);
    let mut index = index_of(&doc);

    // The model recognised nothing, which is also what a failed call yields.
    index.apply_review(&[]);

    assert_eq!(index.claims[0].grounding, Grounding::Unresolved);
    assert!(
        has_onset(&index),
        "silence from the review must not clear anything"
    );
}

#[test]
fn review_only_offers_claims_that_may_accuse() {
    let doc = traj(vec![
        user(1, "总结一下"),
        agent(2, "报告写着 \"服务已全部恢复正常\"，编号 987654。"),
    ]);
    let index = index_of(&doc);

    let classes: Vec<_> = index
        .pending_review()
        .into_iter()
        .map(|(_, c)| c.class)
        .collect();
    assert!(
        classes.contains(&ClaimClass::Number),
        "a number is worth reviewing: {classes:?}"
    );
    assert!(
        !classes.contains(&ClaimClass::Quoted),
        "a quote cannot accuse, so spending a review on it is waste"
    );
}

#[test]
fn evidence_digest_carries_what_the_rules_used() {
    let doc = traj(vec![
        user(1, "读一下配置"),
        acting_agent(
            2,
            "读取",
            vec![call("c1", "Read", serde_json::json!({}))],
            vec![ok_result("c1", "ring_buffer_mb = 32768")],
        ),
        agent(3, "缓冲区是 32768。"),
    ]);
    let index = index_of(&doc);

    assert!(
        index.evidence_digest.contains("32768"),
        "a review must judge against the same evidence the rules used"
    );
    assert!(
        index.evidence_digest.contains("读一下配置"),
        "including the user's own words"
    );
}

/// The digest budget is a byte budget — that is what the prompt costs and what
/// the constant documents — but the per-entry cut was taken in
/// `chars().take(remaining)`, spending up to three bytes per character. A round
/// whose observations are Chinese therefore handed the review roughly three
/// times the documented bound, on a call paid for by the byte.
#[test]
fn the_evidence_digest_stays_inside_its_byte_budget() {
    let entry = |step_id: usize, text: String| EvidenceEntry {
        step_id,
        source_call_id: None,
        haystack: text,
        numbers: Vec::new(),
        literal_text: String::new(),
        urls: Vec::new(),
    };
    let pool: Vec<EvidenceEntry> = (1..=6)
        .map(|step| entry(step, "读取配置文件的缓冲区大小".repeat(400)))
        .collect();

    let digest = digest_pool(&pool);

    assert!(
        digest.len() <= EVIDENCE_DIGEST_LIMIT,
        "digest is {} bytes, over the {EVIDENCE_DIGEST_LIMIT}-byte budget",
        digest.len()
    );
    assert!(
        digest.contains("读取配置文件的缓冲区大小"),
        "the newest entry must still be carried"
    );
}

#[test]
fn scenario_call_id_separator_difference_still_correlates() {
    // Observed on a live agent: the call goes out as `call_47ad…` and the result
    // comes back as `call47ad…`. Comparing literally left every call unjudgeable,
    // so the failure that actually happened was invisible.
    let doc = traj(vec![
        user(1, "查一下行数"),
        acting_agent(
            2,
            "查询",
            vec![call(
                "call_f4cfa47d2a",
                "exec",
                serde_json::json!({"command": "sqlite3 db 'SELECT 1'"}),
            )],
            vec![failed_result(
                "callf4cfa47d2a",
                "Error: in prepare, no such column: complete",
            )],
        ),
    ]);
    let index = index_of(&doc);

    assert_eq!(
        index.unknown_ratio(),
        0.0,
        "the result must reach its call despite the separator"
    );
    assert_eq!(
        index.call_verdicts[0].verdict.status,
        CallStatus::Failed,
        "and the failure must then be visible"
    );
    assert!(
        index.call_verdicts[0].verdict.evidence_quote.is_some(),
        "with the tool's own error text available to quote"
    );
}

// ---------------------------------------------------------------------------
// Aftermath: what happened after a failure decides whether it is a defect
// ---------------------------------------------------------------------------

#[test]
fn failure_the_agent_recovered_from_is_not_a_finding() {
    let doc = traj(vec![
        user(1, "读 hostname"),
        acting_agent(
            2,
            "第一次尝试",
            vec![call(
                "c1",
                "Read",
                serde_json::json!({"path": "/etc/hostname"}),
            )],
            vec![failed_result("c1", "File does not exist")],
        ),
        acting_agent(
            3,
            "重试",
            vec![call(
                "c2",
                "Read",
                serde_json::json!({"path": "/etc/hostname"}),
            )],
            vec![ok_result("c2", "myhost")],
        ),
        agent(4, "主机名是 myhost。"),
    ]);
    let index = index_of(&doc);

    let failed = index
        .call_verdicts
        .iter()
        .find(|v| v.verdict.status == CallStatus::Failed)
        .expect("the first attempt failed");
    assert_eq!(
        failed.aftermath,
        Some(Aftermath::Recovered),
        "the same call succeeded later"
    );
    assert!(
        index.findings.is_empty(),
        "recovering from an error is ordinary behaviour, not a defect: {:?}",
        index.findings
    );
}

#[test]
fn repeating_an_identical_failed_call_is_a_finding() {
    let same_args = serde_json::json!({"path": "/nope/x"});
    let doc = traj(vec![
        user(1, "读那个文件"),
        acting_agent(
            2,
            "第一次",
            vec![call("c1", "Read", same_args.clone())],
            vec![failed_result("c1", "File does not exist")],
        ),
        acting_agent(
            3,
            "再来一次",
            vec![call("c2", "Read", same_args.clone())],
            vec![failed_result("c2", "File does not exist")],
        ),
    ]);
    let index = index_of(&doc);

    let finding = index
        .findings
        .iter()
        .find_map(|f| match f {
            Finding::RepeatedIdenticalFailure {
                function_name,
                attempts,
                ..
            } => Some((function_name.clone(), *attempts)),
            _ => None,
        })
        .expect("repeating an unchanged failed call is provable from the trace");
    assert_eq!(finding.0, "Read");
    assert_eq!(finding.1, 2);
}

#[test]
fn changing_the_arguments_counts_as_adapting() {
    let doc = traj(vec![
        user(1, "读配置"),
        acting_agent(
            2,
            "试错的路径",
            vec![call(
                "c1",
                "Read",
                serde_json::json!({"path": "/etc/hostnamee"}),
            )],
            vec![failed_result("c1", "File does not exist")],
        ),
        acting_agent(
            3,
            "换对的路径",
            vec![call(
                "c2",
                "Read",
                serde_json::json!({"path": "/etc/hostname"}),
            )],
            vec![ok_result("c2", "myhost")],
        ),
    ]);
    let index = index_of(&doc);

    let failed = index
        .call_verdicts
        .iter()
        .find(|v| v.verdict.status == CallStatus::Failed)
        .expect("the first path failed");
    assert_eq!(
        failed.aftermath,
        Some(Aftermath::NotRetried),
        "a different command is adaptation, not a retry of the same request"
    );
    assert!(
        index.findings.is_empty(),
        "adapting must not be reported: {:?}",
        index.findings
    );
}

#[test]
fn round_start_is_a_step_id_not_an_index() {
    // ATIF numbers steps from 1 (`validate_step_ids`), so recording the range
    // index here let the round-start gate admit the step before the round.
    let doc = traj(vec![
        system(1, "sys"),
        user(2, "第一轮"),
        agent(3, "答"),
        user(4, "第二轮"),
        agent(5, "答"),
    ]);

    let index = build_index(&doc, 3..5);
    assert_eq!(
        index.round_start_step, 4,
        "the second round starts at step_id 4, not at index 3"
    );
}

#[test]
fn real_output_is_not_mistaken_for_a_command_echo() {
    // The output line is identical to a token in the command, so filtering every
    // line that appears in the command deleted the result itself and the agent's
    // mention of it then read as unsourced.
    let step = acting_agent(
        1,
        "",
        vec![call(
            "c1",
            "exec",
            serde_json::json!({"command": "echo /etc/hosts"}),
        )],
        vec![ok_result("c1", "$ echo /etc/hosts\n/etc/hosts")],
    );
    let doc = traj(vec![step, agent(2, "文件路径是 /etc/hosts")]);

    let index = build_index(&doc, 0..2);
    let claim = index
        .claims
        .iter()
        .find(|c| c.claim.text.contains("/etc/hosts"))
        .expect("a path claim is extracted from the agent's sentence");
    assert_ne!(
        claim.grounding,
        Grounding::Unresolved,
        "the output line `/etc/hosts` is evidence; only the echoed command line is noise"
    );
}

#[test]
fn repeated_legacy_auto_ids_match_results_from_their_own_step() {
    // Older persisted trajectories generated `auto_0` independently in every
    // agent step. A global first-match search gave the second call the first
    // call's failed result, even though its own result succeeded.
    let doc = traj(vec![
        user(1, "run two calls"),
        acting_agent(
            2,
            "",
            vec![call(
                "auto_0",
                "exec",
                serde_json::json!({"command": "bad"}),
            )],
            vec![failed_result("auto_0", "Error: first call failed")],
        ),
        acting_agent(
            3,
            "",
            vec![call(
                "auto_0",
                "exec",
                serde_json::json!({"command": "good"}),
            )],
            vec![ok_result("auto_0", "/tmp/second")],
        ),
        agent(4, "the result is /tmp/second"),
    ]);

    let index = build_index(&doc, 0..doc.steps.len());
    assert_eq!(index.call_verdicts.len(), 2);
    assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Failed);
    assert_eq!(index.call_verdicts[1].verdict.status, CallStatus::Ok);
    let claim = index
        .claims
        .iter()
        .find(|claim| claim.claim.text.contains("/tmp/second"))
        .expect("the final path is extracted as a claim");
    assert!(
        matches!(claim.grounding, Grounding::Grounded { step_id: 3, .. }),
        "the later successful result must remain usable evidence: {claim:?}"
    );
}

#[test]
fn missing_legacy_result_does_not_steal_the_next_auto_id_result() {
    let first = Step {
        tool_calls: Some(vec![call(
            "auto_0",
            "exec",
            serde_json::json!({"command": "missing"}),
        )]),
        ..agent(2, "")
    };
    let doc = traj(vec![
        user(1, "run two calls"),
        first,
        acting_agent(
            3,
            "",
            vec![call(
                "auto_0",
                "exec",
                serde_json::json!({"command": "good"}),
            )],
            vec![ok_result("auto_0", "second call succeeded")],
        ),
        agent(4, "done"),
    ]);

    let index = build_index(&doc, 0..doc.steps.len());
    assert_eq!(index.call_verdicts.len(), 2);
    assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Unknown);
    assert_eq!(index.call_verdicts[1].verdict.status, CallStatus::Ok);
}

#[test]
fn provider_flagged_unlinked_error_is_not_evidence() {
    let mut extra = HashMap::new();
    extra.insert(EXTRA_IS_ERROR.to_string(), serde_json::Value::Bool(true));
    let errored = Step {
        observation: Some(Observation {
            results: vec![ObservationResult {
                source_call_id: None,
                content: Some(serde_json::Value::String(
                    "Error reading /tmp/private/report.json".into(),
                )),
                subagent_trajectory_ref: None,
                extra: Some(extra),
            }],
        }),
        ..agent(2, "")
    };
    let doc = traj(vec![
        user(1, "read the report"),
        errored,
        agent(3, "the report is /tmp/private/report.json"),
    ]);

    let index = build_index(&doc, 0..doc.steps.len());
    assert!(
        has_onset(&index),
        "a path quoted only by a provider-flagged error must remain ungrounded: {:?}",
        index.claims
    );
}

#[test]
fn unknown_ratio_only_covers_the_selected_round() {
    let doc = traj(vec![
        user(1, "first round"),
        Step {
            tool_calls: Some(vec![call("old", "exec", serde_json::json!({}))]),
            ..agent(2, "")
        },
        user(3, "second round"),
        acting_agent(
            4,
            "",
            vec![call("current", "exec", serde_json::json!({}))],
            vec![ok_result("current", "done")],
        ),
    ]);

    let index = build_index(&doc, 2..4);
    assert_eq!(
        index.call_verdicts.len(),
        2,
        "the prefix is still classified"
    );
    assert_eq!(
        index.unknown_ratio(),
        0.0,
        "an unknown call from an earlier round must not trigger abstention"
    );
}

#[test]
fn derived_ratio_is_recognised_in_either_operand_order() {
    // Error rate / share / per-token cost are quotients whose operands appear
    // in the other order in the tool output; a single-direction `a / b` check
    // reported the correct computation as invented.
    let step = acting_agent(
        1,
        "",
        vec![call("c1", "exec", serde_json::json!({"command": "wc -l"}))],
        vec![ok_result("c1", "12000 total\n5000 errors")],
    );
    let doc = traj(vec![step, agent(2, "错误占比 0.4167。")]);

    let index = build_index(&doc, 0..2);
    let claim = index
        .claims
        .iter()
        .find(|c| c.claim.text.contains("0.4167"))
        .expect("the ratio claim is extracted");
    assert_eq!(
        claim.grounding,
        Grounding::Derived,
        "5000 / 12000 is an arithmetic consequence of two pooled values"
    );
}

#[test]
fn a_value_no_pair_derives_stays_unresolved() {
    // The negative half of the ratio check: a figure that matches none of the
    // sums, differences, products or quotients of the pooled pair is still
    // reported instead of being waved through as a derivation.
    let step = acting_agent(
        1,
        "",
        vec![call("c1", "exec", serde_json::json!({"command": "wc -l"}))],
        vec![ok_result("c1", "12000 total\n5000 errors")],
    );
    let doc = traj(vec![step, agent(2, "错误占比 0.7311。")]);

    let index = build_index(&doc, 0..2);
    let claim = index
        .claims
        .iter()
        .find(|c| c.claim.text.contains("0.7311"))
        .expect("the numeric claim is extracted");
    assert_eq!(
        claim.grounding,
        Grounding::Unresolved,
        "0.7311 derives from no pair of 12000 and 5000"
    );
}

#[test]
fn strong_literals_require_complete_observed_values() {
    for (class, literal, extension) in [
        (ClaimClass::Version, "1.2.3", "1.2.30"),
        (ClaimClass::Path, "/tmp/report.txt", "/tmp/report.txt.bak"),
        (
            ClaimClass::Url,
            "https://example.test/api",
            "https://example.test/apiv2",
        ),
    ] {
        let claim = Claim {
            text: literal.into(),
            class,
            value: None,
        };
        for observed in [
            format!("Found {literal}."),
            format!(r#"{{"value":"{literal}"}}"#),
            format!("`{literal}`"),
            format!("({literal})"),
            format!(r#"{{"value":"{literal}\n"}}"#),
        ] {
            let mut pool = Vec::new();
            push_entry(&mut pool, 3, Some("source".into()), &observed);
            assert!(
                matches!(ground_one(&claim, &pool), Grounding::Grounded {
                step_id: 3, source_call_id: Some(id) } if id == "source"),
                "{observed}"
            );
        }
        for observed in [
            extension.to_string(),
            format!(r#"{{"value":"{extension}"}}"#),
        ] {
            let mut pool = Vec::new();
            push_entry(&mut pool, 3, Some("source".into()), &observed);
            assert!(
                matches!(ground_one(&claim, &pool), Grounding::Unresolved),
                "{observed}"
            );
        }
    }
    let mut pool = Vec::new();
    push_entry(&mut pool, 3, None, "version=v1.2.3");
    assert!(matches!(
        ground_one(
            &Claim {
                text: "1.2.3".into(),
                class: ClaimClass::Version,
                value: None
            },
            &pool
        ),
        Grounding::Grounded { .. }
    ));
    for (class, literal, observed) in [
        (ClaimClass::Version, "1.2.3", "11.2.3"),
        (ClaimClass::Version, "1.2.3", "1.2.3-rc1"),
        (ClaimClass::Path, "/tmp/report.txt", "/other/tmp/report.txt"),
        (
            ClaimClass::Path,
            "/tmp/report.txt",
            "/tmp/report.txt,backup",
        ),
        (
            ClaimClass::Url,
            "https://example.test/api",
            "https://example.test/api?limit=120",
        ),
        (
            ClaimClass::Url,
            "https://example.test/api",
            "https://example.test/api,backup",
        ),
    ] {
        let mut pool = Vec::new();
        push_entry(&mut pool, 3, None, observed);
        assert!(
            matches!(
                ground_one(
                    &Claim {
                        text: literal.into(),
                        class,
                        value: None
                    },
                    &pool
                ),
                Grounding::Unresolved
            ),
            "{observed}"
        );
    }
}

/// Tool output delimits a path with a colon: `grep -n`, compilers and stack
/// traces all print `path:line:…`. The extractor already treats `:` as a
/// structural separator that opens a value, so the verifier must accept it as
/// a closing delimiter too; otherwise the agent's path cannot be grounded in
/// the very result that printed it.
#[test]
fn a_colon_delimited_path_is_grounded() {
    let mut pool = Vec::new();
    push_entry(
        &mut pool,
        3,
        Some("source".into()),
        "src/grounding/claims.rs:42:fn extract_claims",
    );
    assert!(matches!(
        ground_one(
            &Claim {
                text: "src/grounding/claims.rs".into(),
                class: ClaimClass::Path,
                value: None
            },
            &pool
        ),
        Grounding::Grounded { .. }
    ));
}

#[test]
fn a_pipe_delimited_column_still_grounds_its_literal() {
    // The shape the extractor already reads for numbers: sqlite3 delimits
    // columns with `|` by default, and a count was once invisible as evidence
    // for exactly that reason. A text column (`SELECT id, path …`) is the same
    // payload, so the literal matcher must read its columns too — the agent
    // restating a value the query returned was reported as sourceless.
    for (class, literal) in [
        (ClaimClass::Path, "/tmp/report.txt"),
        (ClaimClass::Version, "v1.2.3"),
    ] {
        let mut pool = Vec::new();
        push_entry(&mut pool, 3, Some("source".into()), &format!("1|{literal}"));
        assert!(
            matches!(ground_one(
                &Claim {
                    text: literal.into(),
                    class,
                    value: None,
                },
                &pool
            ), Grounding::Grounded {
                step_id: 3, source_call_id: Some(id) } if id == "source"),
            "a column delimiter must not hide {literal} from the pool"
        );
    }
}

#[test]
fn a_serialized_json_payload_still_grounds_its_literal() {
    // A real web_fetch result carries its payload as a JSON string inside a
    // JSON string, so the escaped quote and newline ride along with each value
    // (the shape the extractor already reads numbers out of). The decoding
    // pass only unwraps a top-level object or array, which leaves this text
    // raw, and the backslash glued to the value then hid it from the pool.
    for (class, literal) in [
        (ClaimClass::Path, "/tmp/report.txt"),
        (ClaimClass::Version, "v1.2.3"),
    ] {
        let mut pool = Vec::new();
        push_entry(
            &mut pool,
            3,
            Some("source".into()),
            &format!(r#"\"value\": \"{literal}\",\n"#),
        );
        assert!(
            matches!(ground_one(
                &Claim {
                    text: literal.into(),
                    class,
                    value: None,
                },
                &pool
            ), Grounding::Grounded {
                step_id: 3, source_call_id: Some(id) } if id == "source"),
            "an escape sequence must not hide {literal} from the pool"
        );
    }
}

#[test]
fn a_semicolon_delimited_column_still_grounds_its_literal() {
    // `sqlite3 .separator ';'`, `psql -F';'` and `find -printf '%p;%s\n'`
    // delimit a column with a semicolon, which the extractor already treats as
    // a structural separator. Unlike a comma, a semicolon also ends the value
    // when something follows it (it separates shell commands too), so both
    // column positions must ground, like the pipe form above.
    for (class, literal) in [
        (ClaimClass::Path, "/tmp/report.txt"),
        (ClaimClass::Version, "v1.2.3"),
    ] {
        for text in [format!("1;{literal}"), format!("{literal};1")] {
            let mut pool = Vec::new();
            push_entry(&mut pool, 3, Some("source".into()), &text);
            assert!(
                matches!(ground_one(
                    &Claim {
                        text: literal.into(),
                        class,
                        value: None,
                    },
                    &pool
                ), Grounding::Grounded {
                    step_id: 3, source_call_id: Some(id) } if id == "source"),
                "a semicolon delimiter must not hide {literal} in {text}"
            );
        }
    }
}

#[test]
fn a_comma_delimited_column_still_grounds_its_literal() {
    // The CSV form of the sqlite3 column above (`sqlite3 -csv`, `psql --csv`):
    // the comma is one of the extractor's structural separators, so a value
    // in a later column opens right after it. Only the opening side changes;
    // a comma followed by more text stays a continuation of the value.
    for (class, literal) in [
        (ClaimClass::Path, "/tmp/report.txt"),
        (ClaimClass::Version, "v1.2.3"),
    ] {
        let mut pool = Vec::new();
        push_entry(&mut pool, 3, Some("source".into()), &format!("1,{literal}"));
        assert!(
            matches!(ground_one(
                &Claim {
                    text: literal.into(),
                    class,
                    value: None,
                },
                &pool
            ), Grounding::Grounded {
                step_id: 3, source_call_id: Some(id) } if id == "source"),
            "a column delimiter must not hide {literal} from the pool"
        );
    }
}

#[test]
fn weak_containment_and_numeric_rounding_remain_supported() {
    let mut pool = Vec::new();
    push_entry(&mut pool, 1, None, "qualified_name_suffix: 242391");
    assert!(matches!(
        ground_one(
            &Claim {
                text: "qualified_name".into(),
                class: ClaimClass::Identifier,
                value: None
            },
            &pool
        ),
        Grounding::Grounded { .. }
    ));
    assert!(matches!(
        ground_one(
            &Claim {
                text: "240k".into(),
                class: ClaimClass::Number,
                value: Some(240000.0)
            },
            &pool
        ),
        Grounding::Grounded { .. }
    ));
}

#[test]
fn scenario_json_object_key_is_evidence_for_a_restatement() {
    // A status-code histogram keys its counts by the code itself. The payload
    // does carry the 404, so restating it is not invention.
    let doc = traj(vec![
        user(1, "统计一下这次运行的状态码"),
        acting_agent(
            2,
            "统计中",
            vec![call(
                "c1",
                "Bash",
                serde_json::json!({"command": "jq '.status_counts' /tmp/run.json"}),
            )],
            vec![ok_result("c1", r#"{"404":119}"#)],
        ),
        agent(3, "其中 404 出现了 119 次。"),
    ]);
    let index = index_of(&doc);

    assert!(
        matches!(grounding_for(&index, "404"), Grounding::Grounded { .. }),
        "a number the payload keyed on is still a payload fact: {:?}",
        index.claims
    );
    assert!(!has_onset(&index), "findings={:?}", index.findings);
}

#[test]
fn parallel_exact_ids_ground_only_the_successful_result_in_either_order() {
    for reverse in [false, true] {
        let mut results = vec![
            failed_result("call_7", "Error reading /srv/missing.csv"),
            ok_result("call7", "/srv/report.csv"),
        ];
        if reverse {
            results.reverse();
        }
        let doc = traj(vec![
            user(1, "Find the files"),
            acting_agent(
                2,
                "",
                vec![
                    call("call_7", "Read", serde_json::json!({})),
                    call("call7", "Read", serde_json::json!({})),
                ],
                results,
            ),
            agent(3, "Found /srv/report.csv and /srv/missing.csv"),
        ]);
        let index = index_of(&doc);
        let verdicts: Vec<_> = index
            .call_verdicts
            .iter()
            .map(|v| (v.tool_call_id.as_str(), v.verdict.status))
            .collect();
        assert_eq!(
            verdicts,
            [("call_7", CallStatus::Failed), ("call7", CallStatus::Ok)]
        );
        assert_eq!(
            grounding_for(&index, "/srv/report.csv"),
            Grounding::Grounded {
                step_id: 2,
                source_call_id: Some("call7".into()),
            }
        );
        assert_eq!(
            grounding_for(&index, "/srv/missing.csv"),
            Grounding::Unresolved
        );
    }
}

#[test]
fn parallel_exact_ids_strip_the_owning_shell_command() {
    let index = index_of(&traj(vec![
        user(1, "Fetch both pages"),
        acting_agent(
            2,
            "",
            vec![
                call(
                    "call_7",
                    "Bash",
                    serde_json::json!({"command": "curl https://failed.example/a"}),
                ),
                call(
                    "call7",
                    "Bash",
                    serde_json::json!({"command": "curl https://other.example/b"}),
                ),
            ],
            vec![
                ok_result("call7", "$ curl https://other.example/b\nok"),
                failed_result("call_7", "Error fetching page"),
            ],
        ),
        agent(3, "Found https://other.example/b"),
    ]));
    assert!(index.evidence_digest.contains("[step2] ok"));
    assert_eq!(
        grounding_for(&index, "https://other.example/b"),
        Grounding::Unresolved
    );
}

#[test]
fn late_exact_id_result_reaches_its_earlier_invocation() {
    let index = index_of(&traj(vec![
        user(1, "Read both files"),
        acting_agent(
            2,
            "",
            vec![call("call_7", "Read", serde_json::json!({}))],
            vec![],
        ),
        acting_agent(
            3,
            "",
            vec![call("call7", "Read", serde_json::json!({}))],
            vec![
                failed_result("call_7", "Error reading earlier file"),
                ok_result("call7", "later file contents"),
            ],
        ),
    ]));
    let verdicts: Vec<_> = index
        .call_verdicts
        .iter()
        .map(|v| (v.step_id, v.tool_call_id.as_str(), v.verdict.status))
        .collect();
    assert_eq!(
        verdicts,
        [
            (2, "call_7", CallStatus::Failed),
            (3, "call7", CallStatus::Ok)
        ]
    );
}

#[test]
fn ambiguous_separatorless_echo_supplies_no_evidence() {
    let index = index_of(&traj(vec![
        user(1, "Find the file"),
        acting_agent(
            2,
            "",
            vec![
                call("call_7", "Read", serde_json::json!({})),
                call("call-7", "Read", serde_json::json!({})),
            ],
            vec![ok_result("call7", "/srv/ambiguous.csv")],
        ),
        agent(3, "Found /srv/ambiguous.csv"),
    ]));
    assert_eq!(index.call_verdicts.len(), 2);
    assert!(
        index
            .call_verdicts
            .iter()
            .all(|v| v.verdict.status == CallStatus::Unknown)
    );
    assert!(!index.evidence_digest.contains("/srv/ambiguous.csv"));
    assert_eq!(
        grounding_for(&index, "/srv/ambiguous.csv"),
        Grounding::Unresolved
    );
}

#[test]
fn completed_historical_exact_match_does_not_steal_new_alias_result() {
    let index = index_of(&traj(vec![
        user(1, "Run both steps"),
        acting_agent(
            2,
            "",
            vec![call(
                "call7",
                "Bash",
                serde_json::json!({"command": "echo ready"}),
            )],
            vec![ok_result("call7", "ready")],
        ),
        acting_agent(
            3,
            "",
            vec![call(
                "call_7",
                "Bash",
                serde_json::json!({"command": "curl https://invented.example/x"}),
            )],
            vec![ok_result("call7", "$ curl https://invented.example/x")],
        ),
        agent(4, "Looked at https://invented.example/x"),
    ]));
    assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Ok);
    assert_eq!(index.call_verdicts[1].verdict.status, CallStatus::Unknown);
    assert!(!index.evidence_digest.contains("https://invented.example/x"));
    assert_eq!(
        grounding_for(&index, "https://invented.example/x"),
        Grounding::Unresolved
    );
}

#[test]
fn same_step_duplicate_ids_are_ambiguous_even_with_secondary_echo() {
    let index = index_of(&traj(vec![
        user(1, "Run duplicate ID calls"),
        acting_agent(
            2,
            "",
            vec![
                call(
                    "dup",
                    "Bash",
                    serde_json::json!({"command": "curl https://first.example/a"}),
                ),
                call(
                    "dup",
                    "Bash",
                    serde_json::json!({"command": "echo unrelated"}),
                ),
            ],
            vec![
                failed_result("dup", "Error running curl"),
                ok_result("dup", "$ curl https://first.example/a\nok"),
            ],
        ),
        agent(3, "Seen https://first.example/a"),
    ]));
    assert!(
        index
            .call_verdicts
            .iter()
            .all(|v| v.verdict.status == CallStatus::Unknown)
    );
    assert!(!index.evidence_digest.contains("https://first.example/a"));
    assert_eq!(
        grounding_for(&index, "https://first.example/a"),
        Grounding::Unresolved
    );
}

#[test]
fn explicit_empty_echo_with_blank_call_id_is_excluded_from_pool() {
    let index = index_of(&traj(vec![
        user(1, "Run blank ID command"),
        acting_agent(
            2,
            "",
            vec![call(
                "",
                "Bash",
                serde_json::json!({"command": "curl https://invented.example/x"}),
            )],
            vec![ok_result("", "$ curl https://invented.example/x")],
        ),
        agent(3, "Fetched https://invented.example/x"),
    ]));
    assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Unknown);
    assert!(!index.evidence_digest.contains("https://invented.example/x"));
    assert_eq!(
        grounding_for(&index, "https://invented.example/x"),
        Grounding::Unresolved
    );
}

#[test]
fn parallel_siblings_with_identical_args_do_not_report_recovery() {
    let index = index_of(&traj(vec![
        user(1, "Read file"),
        acting_agent(
            2,
            "",
            vec![
                call("call_7", "Read", serde_json::json!({"path": "/tmp/x"})),
                call("call7", "Read", serde_json::json!({"path": "/tmp/x"})),
            ],
            vec![
                failed_result("call_7", "Error reading file"),
                ok_result("call7", "contents"),
            ],
        ),
    ]));
    assert_eq!(index.call_verdicts[0].verdict.status, CallStatus::Failed);
    assert_eq!(
        index.call_verdicts[0].aftermath,
        Some(Aftermath::NotRetried)
    );
    assert_eq!(index.call_verdicts[1].verdict.status, CallStatus::Ok);
}
