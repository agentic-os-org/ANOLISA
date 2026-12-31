//! Verify the final Codex reply and the Providers invoked for each result.

use super::{audit::assert_after_audit, run_mode, setup, start_installed};
use crate::support::Fixture;
use serde_json::{json, Value};
use std::fs;

fn chain(f: &Fixture, on_error: &str, operation: &str) -> Value {
    let mut doc = setup(f);
    doc["spec"]["providers"]["compactor"] = doc["spec"]["providers"]["policy"].clone();
    doc["spec"]["events"]["tool.after"]["steps"] = json!([
        {"id":"mask", "provider":"policy", "operation":"record",
         "effects":["observe","replace_result"], "on_error":on_error},
        {"id":"compress", "provider":"compactor", "operation":operation,
         "effects":["observe","replace_result"], "on_error":"report", "assurance":"best_effort"}
    ]);
    doc
}

#[track_caller]
fn check(
    f: &Fixture,
    doc: &Value,
    mode: &str,
    expected: Value,
    calls: &str,
    failure: Option<&str>,
) {
    let service = start_installed(f, doc);
    let mut launch = run_mode(f, mode);
    launch.env("FAKE_CODEX_VERSION", "0.166.0");
    let output = f.run(launch);
    assert!(
        output.status.success(),
        "{mode}: {}",
        String::from_utf8_lossy(&output.stderr)
    );
    let result: Value = serde_json::from_slice(&output.stdout).unwrap();
    let reply: Value =
        serde_json::from_str(result["results"][2]["stdout"].as_str().unwrap()).unwrap();
    assert_eq!(reply, expected, "{mode}");
    assert_eq!(
        fs::read_to_string(f.root.join("policy-calls")).unwrap(),
        format!("scan_prompt\nscan\nretry\n{calls}")
    );
    service.released(f);
    let status = if mode.starts_with("replace-mcp") || mode == "replace-media" {
        "success"
    } else {
        "unknown"
    };
    assert_after_audit(f, &result["response"], status, failure);
}

#[test]
fn skipped_final_writer_still_delivers_an_earlier_matched_redaction() {
    for (selector, on_error) in [
        ("native:codex:Bash", "withhold_result"),
        ("native:codex:Bash", "report"),
        ("*", "withhold_result"),
    ] {
        let f = Fixture::new();
        let mut doc = chain(&f, on_error, "compact");
        let steps = &mut doc["spec"]["events"]["tool.after"]["steps"];
        steps[0]["match"] = json!({"tools":[selector]});
        steps[1]["match"] = json!({"tools":["native:codex:Read"]});
        check(
            &f,
            &doc,
            "replace",
            json!({"continue":false, "reason":"AW_REDACTED_RESULT"}),
            "record\n",
            None,
        );
    }
}

#[test]
fn matching_writers_deliver_only_the_compacted_redaction() {
    let f = Fixture::new();
    let doc = chain(&f, "withhold_result", "compact");
    check(
        &f,
        &doc,
        "replace",
        json!({"continue":false, "reason":"COMPACTED:AW_REDACTED_RESULT"}),
        "record\ncompact\n",
        None,
    );
}

#[test]
fn earlier_writer_withholding_dominates_a_later_matching_best_effort_writer() {
    for (on_error, mode, operation) in [
        ("withhold_result", "replace-media", "record"),
        ("withhold_result", "replace-media", "compact"),
        ("report", "replace-failure", "record"),
        ("report", "replace-failure", "compact"),
        ("report", "replace-mcp-failure", "compact"),
        ("withhold_result", "replace-failure", "compact"),
    ] {
        let f = Fixture::new();
        let doc = chain(&f, on_error, operation);
        let failure = mode.ends_with("-failure").then_some(on_error);
        check(
            &f,
            &doc,
            mode,
            json!({"continue":false, "reason":"AW result withheld"}),
            "record\n",
            failure,
        );
    }
}

#[test]
fn unmatched_mandatory_writer_does_not_withhold_an_optional_failure() {
    let f = Fixture::new();
    let mut doc = chain(&f, "withhold_result", "record");
    doc["spec"]["events"]["tool.after"]["steps"][0]["match"] =
        json!({"tools":["native:codex:Read"]});
    check(
        &f,
        &doc,
        "replace-failure",
        json!({}),
        "record\n",
        Some("report"),
    );
}
