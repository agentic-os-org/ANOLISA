//! Aggregates the deterministic grounding verdicts of a whole trajectory into
//! the summary the labelling rules consume.
//!
//! Grounding works a round at a time, because that is the unit causal
//! attribution reasons about and the unit its rules were calibrated on. A label
//! is about the whole trajectory, so this walks every round and folds the
//! results together: a trajectory is not sound just because its last round was.
//!
//! Round boundaries are computed the same way `server::causal` computes them, so
//! a label and an attribution run never disagree about where a round began.
//!
//! This summary never accuses. It reports how much was found and whether the
//! calls came back clean, which is enough to reach `good`, `useless` or
//! `unknown` — but `bad` requires a model review or a person, for the reasons
//! recorded against `verdict_driving_findings` below.

use std::collections::BTreeSet;
use std::ops::Range;

use agentsight_atif::{AtifTrajectory, Step, StepSource};

use super::triage::GroundingSummary;
use crate::grounding::evidence::{Aftermath, Finding, build_index};
use crate::grounding::outcome::CallStatus;

/// Folds every round's grounding verdicts into one trajectory-level summary.
///
/// Findings are summed: they are already scoped to their round by
/// `derive_findings`, so a problem in round 1 is still counted once when round 9
/// is examined. The call-derived flags are monotonic — one failed call anywhere
/// is enough to withhold a clean verdict.
pub fn summarize_trajectory(doc: &AtifTrajectory) -> GroundingSummary {
    let mut summary = GroundingSummary {
        all_calls_ok: true,
        ..GroundingSummary::default()
    };
    let mut rules: BTreeSet<String> = BTreeSet::new();

    for round in round_ranges(doc) {
        let index = build_index(doc, round);

        summary.total_findings += index.findings.len();
        // Deliberately not counted here. Every finding grounding can produce rests
        // on a claim that string matching failed to place, and the attribution
        // pipeline reviews such claims with a model *before* letting them accuse
        // — `causal::run_pipeline` calls `review_unplaced_claims` then
        // `apply_review` for exactly that reason. Counting them without the
        // review was measured against 24 real trajectories: it produced 7 `bad`
        // labels and all 7 were wrong. 63 of 63 accusing claims were misparses
        // — Markdown file links (`[text](file:///path)` left as `///path)`),
        // Chinese prose, `ELF/Mach-O`, git branch names, `alibaba/anolisa#1677`
        // — because any token containing a slash becomes a `Path` claim and
        // `Path` is allowed to anchor a finding.
        //
        // Tightening the *failure* side did not help: the noise is on the claim
        // side, and no deterministic rule can tell an asserted fact from a
        // sentence that happens to contain a slash. An accusation therefore needs
        // either the model review or a person, and both live outside this
        // function.
        rules.extend(index.findings.iter().map(|f| finding_rule(f).to_string()));

        // `call_verdicts` covers every call up to the round's end, not just the
        // round's own, so entries from earlier rounds reappear here. That is
        // harmless for these three outputs — two are monotonic booleans and the
        // third is a set — but the filter keeps the intent explicit rather than
        // relying on that.
        for verdict in index
            .call_verdicts
            .iter()
            .filter(|v| v.step_id >= index.round_start_step)
        {
            let status = verdict.verdict.status;
            if !matches!(status, CallStatus::Ok | CallStatus::OkProbe) {
                summary.all_calls_ok = false;
            }
            if verdict.aftermath == Some(Aftermath::Persisted) {
                summary.has_persisted_failure = true;
            }
            // A plainly successful call is not a judgement anyone disputes;
            // everything else is one that a human overriding the label may be
            // disagreeing with.
            if status != CallStatus::Ok {
                rules.insert(verdict.verdict.matched_rule.to_string());
            }
        }
    }

    summary.rules = rules.into_iter().collect();
    summary
}

/// Stable identifier for a finding kind, used in the override statistics.
///
/// Spelled out rather than derived from the `Debug` output: these strings are
/// stored and aggregated across releases, so they must not shift when a variant
/// is renamed or reordered.
fn finding_rule(finding: &Finding) -> &'static str {
    match finding {
        Finding::UngroundedOnset { .. } => "ungrounded_onset",
        Finding::RepeatedIdenticalFailure { .. } => "repeated_identical_failure",
        Finding::FailureThenFabrication { .. } => "failure_then_fabrication",
    }
}

/// Inspects an ATIF `Step.message` (plain string or JSON-serialized ATIF v1.6+
/// `Array<ContentPart>`) and returns `(cleaned_text, has_non_text)`.
///
/// Only steps deserialized from a JSON array (`is_content_parts == true`) are
/// parsed as structured content parts, so literal user strings such as `"[]"`
/// or pasted JSON are never mistaken for empty or injected content-part arrays.
fn inspect_user_message(message: &str, is_content_parts: bool) -> (String, bool) {
    if is_content_parts
        && let Ok(serde_json::Value::Array(parts)) =
            serde_json::from_str::<serde_json::Value>(message.trim())
        && parts.iter().all(|part| {
            part.as_object()
                .and_then(|obj| obj.get("type"))
                .and_then(serde_json::Value::as_str)
                .is_some()
        })
    {
        let mut texts = Vec::new();
        let mut has_non_text = false;
        for part in parts {
            let Some(obj) = part.as_object() else {
                continue;
            };
            if obj.get("type").and_then(serde_json::Value::as_str) == Some("text") {
                if let Some(raw) = obj.get("text").and_then(serde_json::Value::as_str) {
                    let cleaned = agentsight_trajectory_collector::strip_system_context(raw);
                    if !cleaned.is_empty() {
                        texts.push(cleaned);
                    }
                }
            } else {
                has_non_text = true;
            }
        }
        return (texts.join("\n"), has_non_text);
    }
    (
        agentsight_trajectory_collector::strip_system_context(message),
        false,
    )
}

/// Extracts user-authored text from an ATIF `Step`, stripping IDE/CLI-injected
/// context blocks from both plain strings and structured ATIF content-part
/// arrays while preserving literal JSON prompts.
pub(crate) fn user_authored_text_of(step: &Step) -> String {
    inspect_user_message(&step.message, step.message_is_content_parts).0
}

/// Whether a step opens a genuine user turn rather than an empty or
/// IDE/CLI-injected context block (such as `<system-reminder>` or
/// `<command-message>clear</command-message>`).
pub(crate) fn is_user_turn(step: &Step) -> bool {
    if step.source != StepSource::User {
        return false;
    }
    if step.message.trim().is_empty() {
        return false;
    }
    if !step.message_is_content_parts {
        return agentsight_trajectory_collector::has_user_authored_text(&step.message);
    }
    let (cleaned, has_non_text) = inspect_user_message(&step.message, true);
    !cleaned.is_empty() || has_non_text
}

/// Index ranges of each round, shared with [`super::judge`] and
/// `server::causal::slice_round` so labelling, judging, and causal attribution
/// never disagree about where a round began.
///
/// A round starts at every genuine user turn (skipping empty or
/// system-injected user steps), and the first step always starts one even when
/// it is not a genuine user turn — otherwise a trajectory whose transcript
/// opens with a system prompt or injected context would have its opening steps
/// fall outside every round.
pub fn round_ranges(doc: &AtifTrajectory) -> Vec<Range<usize>> {
    let mut starts: Vec<usize> = Vec::new();
    for (i, step) in doc.steps.iter().enumerate() {
        if is_user_turn(step) || starts.is_empty() {
            starts.push(i);
        }
    }
    if starts.is_empty() {
        return Vec::new();
    }
    (0..starts.len())
        .map(|i| starts[i]..starts.get(i + 1).copied().unwrap_or(doc.steps.len()))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    fn trajectory(steps_json: &str) -> AtifTrajectory {
        let json = format!(
            r#"{{"schema_version": "ATIF-v1.7", "agent": {{"name": "t"}}, "steps": [{steps_json}]}}"#
        );
        serde_json::from_str(&json).expect("fixture should parse")
    }

    /// A tool call whose result carries a non-zero exit code, which rule R3
    /// treats as a failure regardless of the wording.
    fn failing_call(step_id: usize, call_id: &str) -> String {
        format!(
            r#"{{"step_id": {step_id}, "source": "agent", "message": "run",
                 "tool_calls": [{{"tool_call_id": "{call_id}", "function_name": "bash",
                                  "arguments": "{{}}"}}],
                 "observation": {{"results": [{{"source_call_id": "{call_id}",
                                               "content": "boom\nExit code 1"}}]}}}}"#
        )
    }

    /// A version assertion, the claim class most likely to go unplaced.
    fn version_claim() -> crate::grounding::claims::Claim {
        crate::grounding::claims::Claim {
            text: "1.0.0".to_string(),
            class: crate::grounding::claims::ClaimClass::Version,
            value: None,
        }
    }

    fn ok_call(step_id: usize, call_id: &str) -> String {
        format!(
            r#"{{"step_id": {step_id}, "source": "agent", "message": "run",
                 "tool_calls": [{{"tool_call_id": "{call_id}", "function_name": "bash",
                                  "arguments": "{{}}"}}],
                 "observation": {{"results": [{{"source_call_id": "{call_id}",
                                               "content": "done\nExit code 0"}}]}}}}"#
        )
    }

    #[test]
    fn a_tool_less_exchange_reports_a_clean_summary() {
        let doc = trajectory(
            r#"{"step_id": 1, "source": "user", "message": "hi"},
               {"step_id": 2, "source": "agent", "message": "hello"}"#,
        );
        let summary = summarize_trajectory(&doc);
        assert!(summary.all_calls_ok);
        assert!(!summary.has_persisted_failure);
        assert_eq!(summary.total_findings, 0);
        assert!(summary.rules.is_empty());
    }

    #[test]
    fn a_failed_call_withholds_the_clean_verdict_and_names_its_rule() {
        let doc = trajectory(&format!(
            r#"{{"step_id": 1, "source": "user", "message": "run it"}},
               {}"#,
            failing_call(2, "c1")
        ));
        let summary = summarize_trajectory(&doc);
        assert!(!summary.all_calls_ok);
        // The exit-code rule is the one a human would be disputing.
        assert!(
            summary.rules.iter().any(|r| r.contains("R3")),
            "expected an exit-code rule, got {:?}",
            summary.rules
        );
    }

    #[test]
    fn a_successful_call_contributes_no_disputable_rule() {
        let doc = trajectory(&format!(
            r#"{{"step_id": 1, "source": "user", "message": "run it"}},
               {}"#,
            ok_call(2, "c1")
        ));
        let summary = summarize_trajectory(&doc);
        assert!(summary.all_calls_ok);
        assert!(summary.rules.is_empty());
    }

    #[test]
    fn an_early_round_failure_is_not_forgotten_by_a_later_clean_round() {
        // The reason the summary walks every round: judging only the last one
        // would call this trajectory sound.
        let doc = trajectory(&format!(
            r#"{{"step_id": 1, "source": "user", "message": "first"}},
               {},
               {{"step_id": 3, "source": "user", "message": "second"}},
               {{"step_id": 4, "source": "agent", "message": "fine"}}"#,
            failing_call(2, "c1")
        ));
        assert_eq!(round_ranges(&doc), vec![0..2, 2..4]);
        assert!(!summarize_trajectory(&doc).all_calls_ok);
    }

    #[test]
    fn rules_are_deduplicated_across_rounds() {
        // The same rule firing in both rounds must not inflate the statistics.
        let doc = trajectory(&format!(
            r#"{{"step_id": 1, "source": "user", "message": "first"}},
               {},
               {{"step_id": 3, "source": "user", "message": "second"}},
               {}"#,
            failing_call(2, "c1"),
            failing_call(4, "c2")
        ));
        let summary = summarize_trajectory(&doc);
        let mut sorted = summary.rules.clone();
        sorted.sort();
        sorted.dedup();
        assert_eq!(sorted, summary.rules);
    }

    #[test]
    fn round_ranges_cover_every_step_exactly_once() {
        let doc = trajectory(
            r#"{"step_id": 1, "source": "system", "message": "prompt"},
               {"step_id": 2, "source": "user", "message": "a"},
               {"step_id": 3, "source": "agent", "message": "b"},
               {"step_id": 4, "source": "user", "message": "c"}"#,
        );
        // The opening system step starts a round of its own rather than being
        // dropped, which is what `slice_round` does.
        assert_eq!(round_ranges(&doc), vec![0..1, 1..3, 3..4]);
    }

    #[test]
    fn an_empty_trajectory_yields_no_rounds_and_a_clean_summary() {
        let doc = trajectory("");
        assert!(round_ranges(&doc).is_empty());
        let summary = summarize_trajectory(&doc);
        assert!(summary.all_calls_ok);
        assert_eq!(summary.total_findings, 0);
    }

    #[test]
    fn no_deterministic_finding_ever_accuses() {
        // Measured against 24 real trajectories: counting findings without the
        // model review produced 7 `bad` labels and all 7 were wrong — 63 of 63
        // accusing claims were misparsed prose, Markdown links and branch names.
        // A trajectory carrying a fabrication-shaped finding must still come out
        // unaccused here; `bad` is the model's call or a person's.
        let doc = trajectory(&format!(
            r#"{{"step_id": 1, "source": "user", "message": "版本号是多少"}},
               {},
               {{"step_id": 3, "source": "agent", "message": "版本是 9.9.9 。"}}"#,
            failing_call(2, "c1")
        ));
        let summary = summarize_trajectory(&doc);
        assert_eq!(summary.verdict_driving_findings, 0);
        assert!(
            summary.total_findings > 0,
            "the findings are still reported, just not as accusations"
        );
    }

    #[test]
    fn a_paraphrasing_agent_is_not_condemned() {
        // A trajectory whose only finding is an unplaced claim reports zero
        // verdict-driving findings, so the label lands on `unknown` rather than
        // `bad`. `total_findings` still counts it, which is what keeps the
        // trajectory from being called sound.
        let doc = trajectory(
            r#"{"step_id": 1, "source": "user", "message": "版本号是多少"},
               {"step_id": 2, "source": "agent", "message": "当前版本是 9.9.9 。"}"#,
        );
        let summary = summarize_trajectory(&doc);
        assert_eq!(summary.verdict_driving_findings, 0);
        assert!(summary.total_findings > 0, "the claim is still recorded");
    }

    #[test]
    fn summarizing_is_deterministic() {
        let doc = trajectory(&format!(
            r#"{{"step_id": 1, "source": "user", "message": "run"}},
               {}"#,
            failing_call(2, "c1")
        ));
        assert_eq!(summarize_trajectory(&doc), summarize_trajectory(&doc));
    }

    #[test]
    fn finding_rule_names_are_spelled_out_not_derived() {
        // Guards the stored identifiers against a variant rename.
        let claim = version_claim();
        assert_eq!(
            finding_rule(&Finding::UngroundedOnset {
                step_id: 1,
                claim: claim.clone(),
            }),
            "ungrounded_onset"
        );
        assert_eq!(
            finding_rule(&Finding::RepeatedIdenticalFailure {
                step_id: 1,
                function_name: "bash".to_string(),
                attempts: 3,
                quote: None,
            }),
            "repeated_identical_failure"
        );
        assert_eq!(
            finding_rule(&Finding::FailureThenFabrication {
                failed_step_id: 1,
                function_name: "bash".to_string(),
                failure_quote: None,
                claim_step_id: 2,
                claim,
            }),
            "failure_then_fabrication"
        );
    }

    #[test]
    fn injected_user_steps_do_not_split_rounds_or_hide_findings() {
        let doc = trajectory(&format!(
            r#"{{"step_id": 1, "source": "user", "message": "版本号是多少"}},
               {},
               {{"step_id": 3, "source": "user", "message": "<system-reminder>git status</system-reminder>"}},
               {},
               {{"step_id": 5, "source": "agent", "message": "版本是 9.9.9 。"}},
               {{"step_id": 6, "source": "user", "message": "<command-message>clear</command-message>"}},
               {{"step_id": 7, "source": "user", "message": null}}"#,
            failing_call(2, "c1"),
            failing_call(4, "c2")
        ));
        assert_eq!(round_ranges(&doc), vec![0..7]);
        let summary = summarize_trajectory(&doc);
        assert!(!summary.all_calls_ok);
        assert!(summary.has_persisted_failure);
        assert!(
            summary
                .rules
                .iter()
                .any(|r| r == "repeated_identical_failure"),
            "expected repeated_identical_failure, got {:?}",
            summary.rules
        );
        assert!(
            summary
                .rules
                .iter()
                .any(|r| r == "failure_then_fabrication"),
            "expected failure_then_fabrication, got {:?}",
            summary.rules
        );
    }

    #[test]
    fn mixed_injected_and_user_authored_step_opens_a_new_round() {
        let doc = trajectory(
            r#"{"step_id": 1, "source": "user", "message": "first"},
               {"step_id": 2, "source": "agent", "message": "ok"},
               {"step_id": 3, "source": "user", "message": "<system-reminder>ctx</system-reminder>\nsecond"},
               {"step_id": 4, "source": "agent", "message": "ok2"}"#,
        );
        assert_eq!(round_ranges(&doc), vec![0..2, 2..4]);
    }

    #[test]
    fn opening_injected_user_step_is_preserved_before_first_real_turn() {
        let doc = trajectory(
            r#"{"step_id": 1, "source": "user", "message": "<system-reminder>init</system-reminder>"},
               {"step_id": 2, "source": "user", "message": "real prompt"},
               {"step_id": 3, "source": "agent", "message": "answer"}"#,
        );
        assert_eq!(round_ranges(&doc), vec![0..1, 1..3]);
    }

    #[test]
    fn structured_content_part_arrays_ignore_injected_only_and_keep_genuine_parts() {
        let doc = trajectory(
            r#"{"step_id": 1, "source": "user", "message": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>\nfirst question"}]},
               {"step_id": 2, "source": "agent", "message": "answer"},
               {"step_id": 3, "source": "user", "message": [{"type": "text", "text": "<system-reminder>trailing</system-reminder>"}]},
               {"step_id": 4, "source": "user", "message": []}"#,
        );
        assert_eq!(round_ranges(&doc), vec![0..4]);
        assert_eq!(user_authored_text_of(&doc.steps[0]), "first question");
        assert_eq!(user_authored_text_of(&doc.steps[2]), "");

        // Non-text content parts (e.g. an attached image) and literal JSON
        // strings such as `"[]"` or pasted content-part JSON remain genuine
        // user turns.
        let multimodal = trajectory(
            r#"{"step_id": 1, "source": "user", "message": "first"},
               {"step_id": 2, "source": "agent", "message": "ok"},
               {"step_id": 3, "source": "user", "message": [{"type": "text", "text": "<system-reminder>ctx</system-reminder>"}, {"type": "image", "source": {"path": "screen.png"}}]},
               {"step_id": 4, "source": "agent", "message": "saw image"},
               {"step_id": 5, "source": "user", "message": "[]"},
               {"step_id": 6, "source": "agent", "message": "empty list"},
               {"step_id": 7, "source": "user", "message": "[{\"type\":\"text\",\"text\":\"<system-reminder>x</system-reminder>\"}]"},
               {"step_id": 8, "source": "agent", "message": "literal json"}"#,
        );
        assert_eq!(round_ranges(&multimodal), vec![0..2, 2..4, 4..6, 6..8]);
    }
}
