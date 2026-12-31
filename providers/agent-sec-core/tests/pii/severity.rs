//! A severity threshold selects the action for the entire authorized slot.

use super::*;

const EMAIL: &str = "person@example.org";

fn scanner() -> support::Directory {
    // JSON escapes a newline as \n, so only the decoded text has a word boundary.
    support::Directory::new(json!({"pii":true, "pii_warning":EMAIL, "pii_pattern":r"\bSENSITIVE"}))
}

#[test]
fn default_and_explicit_warn_mask_warnings_but_deny_passes_them() {
    let mut req = mask_request(EMAIL);
    for threshold in [None, Some("warn"), Some("deny")] {
        if let Some(level) = threshold {
            req["config"]["pii"]["min_severity"] = json!(level);
        }
        let d = scanner();
        let reply = run(req.clone(), &d);
        if threshold == Some("deny") {
            assert_eq!(
                reply["effects"],
                json!([{"type":"observe","reason_code":"pii_pass"}])
            );
            assert_eq!(scans(&d).len(), 1);
        } else {
            assert_eq!(reply["effects"][0]["text"], "[MASKED]");
        }
    }
}

#[test]
fn deny_threshold_applies_to_input_withholding_and_final_output_checks() {
    for (text, risk) in [(EMAIL, false), ("SENSITIVE", true)] {
        let mut input = request(false);
        input["event"]["tool"]["input"] = json!({"value":text});
        let mut output = mask_request(text);
        output["config"]["pii"]["output_mode"] = json!("replace_result");
        let mut finalized = output.clone();
        finalized["event"]["name"] = json!("security.violation");
        finalized["operation"] = json!("check_final_tool_output");
        finalized["allowed_effects"] = json!(["observe", "block"]);
        for (mut req, action) in [
            (input, "block"),
            (output, "replace_result"),
            (finalized, "block"),
        ] {
            req["config"]["pii"]["min_severity"] = json!("deny");
            let reply = run(req, &scanner());
            assert_eq!(
                reply["effects"][0]["type"],
                if risk { action } else { "observe" }
            );
        }
    }
}

#[test]
fn deny_masks_every_detected_span_in_a_mixed_json_slot() {
    let result = json!({"contact":EMAIL,"items":["public","SENSITIVE"]});
    let mut req = mask_request(&result.to_string());
    req["config"]["pii"]["min_severity"] = json!("deny");
    req["event"]["tool"]["result"] = result;
    let reply = run(req, &scanner());
    let expected = json!({"contact":"[MASKED]","items":["public","[MASKED]"]});
    assert_eq!(
        reply["effects"],
        json!([{"type":"replace_result","reason_code":"pii_risk","text":expected.to_string()}])
    );
}

fn projected_request(slot: &str, paired: bool) -> Value {
    let mut req = mask_request(slot);
    req["config"]["pii"]["min_severity"] = json!("deny");
    req["event"]["tool"]["result"] = json!({"stdout":slot,"status":0});
    if paired {
        req["event"]["tool"]["result"]["copy"] = json!(slot);
        req["event"]["tool"]["result_projection"]["text_paths"] = json!(["/stdout", "/copy"]);
    }
    req
}

#[test]
fn mixed_nested_and_paired_slots_mask_all_findings_inside_the_slot() {
    for separator in [" ", "\n"] {
        let slot = format!("{EMAIL}{separator}SENSITIVE");
        for pattern in [r"\bSENSITIVE", r"SENSITIVE$"] {
            let d = support::Directory::new(
                json!({"pii":true, "pii_warning":EMAIL, "pii_pattern":pattern}),
            );
            for paired in [false, true] {
                let reply = run(projected_request(&slot, paired), &d);
                assert_eq!(
                    reply["effects"][0]["text"],
                    format!("[MASKED]{separator}[MASKED]"),
                    "separator={separator:?} pattern={pattern} paired={paired}: {reply}"
                );
            }
        }
    }
}

#[test]
fn deny_withholds_serialized_or_contextual_warnings_missing_from_decoded_slot() {
    for (slot, warn_pattern, deny_pattern) in [
        ("WARN\nSECRET_DENY", r"WARN(?=\\n)", "SECRET_DENY"),
        ("WARN\nSECRET_DENY", r"WARN(?=\\n)", r"\bSECRET_DENY"),
        (
            "WARN SECRET_DENY",
            r#"(?<="stdout":")WARN"#,
            r"SECRET_DENY$",
        ),
        (
            "WARN\nSECRET_DENY",
            r#"(?<="stdout":")WARN(?=\n)"#,
            r"SECRET_DENY$",
        ),
    ] {
        let d = support::Directory::new(json!({
            "pii": true,
            "pii_warning_pattern": warn_pattern,
            "pii_warning_replacement": "[W]",
            "pii_pattern": deny_pattern,
            "pii_replacement": "[D]",
        }));
        for paired in [false, true] {
            let reply = run(projected_request(slot, paired), &d);
            assert_eq!(
                reply["effects"][0]["text"], WITHHELD,
                "slot={slot:?} warn={warn_pattern} deny={deny_pattern} paired={paired}: {reply}"
            );
        }
    }
}

#[test]
fn nested_and_paired_slots_reject_changes_to_retained_fields() {
    for separator in [" ", "\n"] {
        let slot = format!("header{separator}SENSITIVE");
        for paired in [false, true] {
            for stderr in ["SENSITIVE", EMAIL] {
                let mut req = projected_request(&slot, paired);
                req["event"]["tool"]["result"]["stderr"] = json!(stderr);
                let reply = run(req, &scanner());
                assert_eq!(
                    reply["error_code"], "unsupported_pii_result",
                    "{slot:?} paired={paired} stderr={stderr}"
                );
                assert!(reply.get("effects").is_none());
            }
        }
    }
}
