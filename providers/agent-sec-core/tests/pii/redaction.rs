//! Redaction fidelity and fallback for whole and paired projections.

use super::*;

fn projected(slot: &str, paired: bool) -> Value {
    let mut req = mask_request(slot);
    let tool = &mut req["event"]["tool"];
    tool["result"] = json!({"content":[{"type":"text","text":slot}],"state":"success"});
    if paired {
        tool["result"]["stdout"] = json!(slot);
        tool["result_projection"]["text_paths"] = json!(["/stdout", "/content/0/text"]);
    }
    req
}

#[test]
fn escaped_slots_preserve_decoded_match_boundaries_in_field_context() {
    // Capture the email initial and domain. A JWT with an escaped newline's
    // extra 'n' fails header validation, modeled here by the eyJ lookahead.
    let pattern = concat!(
        r"(?<![\w.+-])([A-Za-z0-9._%+-])[A-Za-z0-9._%+-]{0,63}(@[A-Za-z0-9.-]+\.[A-Za-z]{2,63})(?![\w-])",
        r"|(?<![A-Za-z0-9_-])(?=eyJ)[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{3,}\.[A-Za-z0-9_-]{8,}(?![A-Za-z0-9_-])",
        r"|13800138000|4111111111111111|\bsk-[A-Za-z0-9]{48,}\b|\bBearer [A-Za-z0-9]+",
        r#"|(token=)[^\s"',;]{8,}"#,
    );
    let d = support::Directory::new(
        json!({"pii":true,"pii_pattern":pattern,"pii_replacement":r"\3\1***\2"}),
    );
    for (slot, expected) in [
        ("hi\nzhang.san@company.com.cn", "hi\nz***@company.com.cn"),
        ("记录🙂\u{1b}zhang.san@company.com.cn", "记录🙂\u{1b}z***@company.com.cn"),
        ("13800138000\neyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.abcdefghijklmnopqrstuvwx", "***\n***"),
        ("4111111111111111\n13800138000\nzhang.san@company.com.cn", "***\n***\nz***@company.com.cn"),
        ("Command failed with exit code 7.\n[stdout]\n4111111111111111\nerr\n[stderr]\nzhang.san@company.com.cn",
         "Command failed with exit code 7.\n[stdout]\n***\nerr\n[stderr]\nz***@company.com.cn"),
        ("\"hello\"\tzhang.san@company.com.cn\n9007199254740993\nBearer token",
         "\"hello\"\tz***@company.com.cn\n9007199254740993\n***"),
        ("13800138000\tsk-abcdefghijklmnopqrstuvwxyz0123456789ABCDEFGHIJKLMNOP", "***\t***"),
        ("token=abcdefgh12345678\n", "token=***\n"),
        ("token=abcdefgh12345678\r\n", "token=***\r\n"),
    ] {
        for paired in [false, true] {
            let response = run(projected(slot, paired), &d);
            assert_eq!(response["effects"][0]["text"], expected, "{response}");
        }
    }
}

#[test]
fn escaped_slots_keep_field_context_checks_in_both_views() {
    let slot = "MARKER\ncustomer";
    for paired in [false, true] {
        for separator in [r"\n", r"\\n"] {
            let pattern = format!(r#"MARKER|(?<="text":"MARKER{separator})customer"#);
            let d = support::Directory::new(json!({"pii":true,"pii_pattern":pattern}));
            assert_eq!(
                run(projected(slot, paired), &d)["effects"][0]["text"],
                WITHHELD
            );

            let pattern = format!(r#"MARKER|(?<=MARKER{separator}customer",")type"#);
            let d = support::Directory::new(json!({"pii":true,"pii_pattern":pattern}));
            let reply = run(projected(slot, paired), &d);
            assert_eq!(reply["error_code"], "unsupported_pii_result", "{reply}");
        }
    }

    // A slot copy of the paired JSON separator must not mask a mutated retained key.
    let openclaw_paired = |slot: &str| {
        let mut req = mask_request(slot);
        let tool = &mut req["event"]["tool"];
        tool["result"] = json!({
            "content":[{"text":slot,"type":"text"}],
            "details":{"aggregated":slot}
        });
        tool["result_projection"]["text_paths"] = json!(["/content/0/text", "/details/aggregated"]);
        req
    };
    let separator = r#"","type":"text"}],"details":{"aggregated":""#;
    let d =
        support::Directory::new(json!({"pii":true,"pii_pattern":r#"MARKER|(?<=\nMARKER",")type"#}));
    for prefix in ["line", separator] {
        let slot = format!("{prefix}\nMARKER");
        let reply = run(openclaw_paired(&slot), &d);
        assert_eq!(reply["error_code"], "unsupported_pii_result", "{reply}");
        assert!(reply.get("effects").is_none(), "{reply}");
    }
    let benign = format!("{separator}\nSENSITIVE");
    let d = support::Directory::new(json!({"pii":true}));
    assert_eq!(
        run(openclaw_paired(&benign), &d)["effects"][0]["text"],
        format!("{separator}\n[MASKED]")
    );

    // Single-slot rules matching the whole quoted value still fall back to WITHHELD.
    for (slot, pattern, expected) in [
        ("MARKER", r#""MARKER""#, WITHHELD),
        ("MARKER", "MARKER", "[MASKED]"),
        ("MARKER\nline", "\"MARKER(?:\\\\n|\n)line\"", WITHHELD),
        ("MARKER\nline", "MARKER", "[MASKED]\nline"),
    ] {
        let d = support::Directory::new(json!({"pii":true,"pii_pattern":pattern}));
        assert_eq!(
            run(projected(slot, false), &d)["effects"][0]["text"],
            expected
        );
    }
}

#[test]
fn escaped_slots_withhold_uncovered_serialized_and_new_contextual_findings() {
    for paired in [false, true] {
        for (slot, pattern) in [
            ("MARKER\ncustomer", r"MARKER|(?<=MARKER\\n)customer"),
            ("MARKER\ncustomer", r"MARKER(?:\\ncustomer)?"),
            ("MARKER\n", r"MARKER\\n"),
            (
                "MARKER\ncustomer",
                r#"MARKER|(?<="text":"\[MASKED\]\n)customer"#,
            ),
        ] {
            let d = support::Directory::new(json!({"pii":true,"pii_pattern":pattern}));
            let response = run(projected(slot, paired), &d);
            assert_eq!(
                response["effects"][0]["text"], WITHHELD,
                "{pattern} {response}"
            );
        }
    }
}

#[test]
fn escaped_slots_require_complete_evidence_for_different_redactions() {
    let slot = "hi\nalice";
    let quoted = json!(slot).to_string();
    for (total, truncated, kind, expected) in [
        (1, false, "fixture", "hi\na***"),
        (2, false, "fixture", WITHHELD),
        (1, true, "fixture", WITHHELD),
        (1, false, "other", WITHHELD),
    ] {
        let report = json!({
            "ok":true, "verdict":"deny", "redacted_text":r#""hi\n***""#,
            "summary":{"source":"tool_output", "bytes_scanned":quoted.len(), "truncated":false,
                "ruleset_id":"fixture-v2", "total":total, "findings_truncated":truncated},
            "findings":[{"type":kind, "span":{"start":4,"end":10}}]
        });
        let d = support::Directory::new(json!({
            "pii":true, "pii_pattern":r"([na])a?lice", "pii_replacement":r"\1***",
            "redactions_by_text":{&quoted:{"stdout":report}}
        }));
        assert_eq!(
            run(projected(slot, false), &d)["effects"][0]["text"],
            expected
        );
    }
}

#[test]
fn escaped_slots_reject_inconsistent_redaction_verdicts() {
    let slot = "prefix\nSENSITIVE";
    for paired in [false, true] {
        let req = projected(slot, paired);
        let raw = req["event"]["tool"]["result"].to_string();
        for view in [&raw, &raw.replace(r"\n", "\n")] {
            let pass = json!({"ok":true,"verdict":"pass","summary":{
                "source":"tool_output","truncated":false,"bytes_scanned":view.len(),"ruleset_id":"fixture-v2"}});
            let d = support::Directory::new(
                json!({"pii":true,"redactions_by_text":{view:{"stdout":pass}}}),
            );
            let reply = run(req.clone(), &d);
            assert_eq!(reply["error_code"], "unsupported_pii_result", "{reply}");
        }
    }
}

#[test]
fn mask_rechecks_decoded_strings_in_whole_result_projections() {
    for (nested, withheld) in [("public", false), ("private", true)] {
        let d = support::Directory::new(json!({"pii":true, "pii_pattern":"SENSITIVE|^private$"}));
        let result = json!({"content":SLOT,"nested":[nested]});
        let mut req = mask_request(&result.to_string());
        req["event"]["tool"]["result"] = result;
        let text = run(req, &d)["effects"][0]["text"].clone();
        if withheld {
            assert_eq!(text, WITHHELD);
        } else {
            assert_eq!(
                serde_json::from_str::<Value>(text.as_str().unwrap()).unwrap(),
                json!({"content":"contact [MASKED] for delivery", "nested":["public"]})
            );
        }
    }
}

#[test]
fn whole_projection_matches_the_redaction_of_each_changed_decoded_leaf() {
    let leaf = "记录🙂 \"item\"\\id\tMARKER\ncustomer-123";
    let original = json!({"items":[{"note":leaf}, "public"],"count":2});
    let mut req = mask_request(&original.to_string());
    req["event"]["tool"]["result"] = original.clone();
    for (pattern, withheld) in [
        ("MARKER", false),
        (r"MARKER|(?<=MARKER\n)customer-123", true),
    ] {
        let d = support::Directory::new(json!({"pii":true,"pii_pattern":pattern}));
        let response = run(req.clone(), &d);
        let text = response["effects"][0]["text"].as_str().unwrap();
        if withheld {
            assert_eq!(text, WITHHELD);
        } else {
            assert_eq!(text, original.to_string().replace("MARKER", "[MASKED]"));
        }
        let redacted_inputs: Vec<_> = scans(&d)
            .into_iter()
            .filter(|call| call["argv"][12] == "--redact-output")
            .map(|call| call["text"].clone())
            .collect();
        assert_eq!(redacted_inputs, [json!(original.to_string()), json!(leaf)]);
    }
    let d = support::Directory::new(json!({"pii":true,"pii_pattern":"MARKER",
        "redactions_by_text":{leaf:{"exit":1}}}));
    let response = run(req, &d);
    assert_eq!(response["error_code"], "cli_failed");
    assert!(response.get("effects").is_none());
}

#[test]
fn masked_whole_projection_with_changed_or_colliding_keys_is_withheld() {
    let d = support::Directory::new(json!({"pii":true, "pii_pattern":"SENSITIVE[12]"}));
    for result in [
        json!({"SENSITIVE1":"first","SENSITIVE2":"second"}),
        json!({"SENSITIVE1":"first","public":"second"}),
    ] {
        let mut req = mask_request(&result.to_string());
        req["event"]["tool"]["result"] = result;
        assert_eq!(run(req, &d)["effects"][0]["text"], WITHHELD);
    }
}

#[test]
fn partial_redactions_are_checked_as_decoded_text() {
    let slot = "SENSITIVE\ncustomer";
    let candidate = "[MASKED]\ncustomer";
    for result in [json!(slot), json!({"stdout":slot})] {
        let d = support::Directory::new(json!({"pii":true,
            "pii_pattern":"SENSITIVE|\ncustomer$",
            "redactions_by_text":{slot:{"stdout":{"ok":true,"verdict":"warn","redacted_text":candidate,
                "summary":{"source":"tool_output","truncated":false,"bytes_scanned":slot.len(),"ruleset_id":"fixture-v2"}}}}}));
        let mut req = mask_request(slot);
        req["event"]["tool"]["result"] = result;
        assert_eq!(
            run(req, &d)["effects"],
            json!([{"type":"replace_result","reason_code":"pii_risk","text":WITHHELD}])
        );
        assert!(scans(&d)
            .iter()
            .any(|c| c["text"] == candidate && c["argv"].as_array().unwrap().len() == 12));
    }
}

#[test]
fn malformed_redaction_omission_flags_are_protocol_errors() {
    for flag in [json!("false"), json!(1), Value::Null] {
        let d = support::Directory::new(json!({"pii":true,"redaction":{"stdout":{
            "ok":true,"verdict":"warn","redacted_text":"[MASKED]","summary":{
                "source":"tool_output","truncated":false,"bytes_scanned":SLOT.len(),
                "redacted_text_omitted":flag}}}}));
        let response = run(mask_request(SLOT), &d);
        assert_eq!(response["error_code"], "invalid_scan_result");
        assert!(response.get("effects").is_none());
    }
}

#[test]
fn unusable_redactions_withhold_the_entire_slot() {
    let report = json!({"ok":true, "verdict":"warn", "summary":{
        "source":"tool_output","truncated":false,"bytes_scanned":SLOT.len(),"ruleset_id":"fixture-v2"}});
    let mut omitted = report.clone();
    omitted["redacted_text"] = json!("[REDACTED: output size limit]");
    omitted["summary"]["redacted_text_omitted"] = json!(true);
    let mut pass = report.clone();
    pass["verdict"] = json!("pass");
    pass["redacted_text"] = json!("unusable");
    let mut replies = vec![report.clone(), omitted, pass];
    // The escaped text fits on its own, but the full AW response exceeds its limit.
    for text in [
        String::new(),
        SLOT.into(),
        "\n".repeat(aw_provider::MAX_MESSAGE_BYTES / 2 - 64),
    ] {
        let mut reply = report.clone();
        reply["redacted_text"] = json!(text);
        replies.push(reply);
    }
    for reply in replies {
        let d = support::Directory::new(json!({"pii":true,"redaction":{"stdout":reply}}));
        assert_eq!(
            run(mask_request(SLOT), &d)["effects"],
            json!([{"type":"replace_result","reason_code":"pii_risk","text":WITHHELD}])
        );
    }

    let d = support::Directory::new(json!({"pii":true,"pii_pattern":r#"(?<="value":")private"#}));
    let mut req = mask_request("private");
    req["event"]["tool"]["result"] = json!({"value":"private"});
    assert_eq!(run(req, &d)["effects"][0]["text"], WITHHELD);
}

#[test]
fn redaction_errors_follow_the_invocation_error_path() {
    for (redaction, error) in [
        (json!({"exit":1}), "cli_failed"),
        (json!({"raw":"broken"}), "invalid_scan_result"),
        (
            json!({"stdout":{"ok":true,"verdict":"deny","redacted_text":"untrusted",
            "summary":{"source":"tool_output","bytes_scanned":SLOT.len(),"truncated":false,
                "coverage":{"status":"partial"}}}}),
            "incomplete_pii_scan",
        ),
        (json!({"sleep":10}), "deadline_exceeded"),
    ] {
        let d = support::Directory::new(json!({"pii":true,"redaction":redaction}));
        let mut req = mask_request(SLOT);
        req["budget_ms"] = json!(1500);
        let response = run(req, &d);
        assert_eq!(response["error_code"], error);
        assert!(response.get("effects").is_none());
        assert_eq!(scans(&d).last().unwrap()["argv"][12], "--redact-output");
        d.assert_stopped();
    }
}

#[test]
fn paired_bash_mask_checks_the_complete_retained_result() {
    let native = json!({"aw_result_gate":true, "nested":false, "tool_call":{"name":"bash","input":{}},
        "tool_response":{"isError":false,"content":[{"type":"text","text":SLOT}],
            "value":{"kind":"foreground","stdout":{"text":SLOT},"stderr":{"text":""}},
            "meta":{"cwd":"/workspace"}}});
    let mut req = mask_request(SLOT);
    req["event"]["tool"]["result"] = native["tool_response"].clone();
    req["event"]["tool"]["result_projection"] =
        aw_adapter::projection::project("deepseek-harness", &native).unwrap();
    let d = support::Directory::new(json!({"pii":true}));
    let response = run(req.clone(), &d);
    assert_eq!(
        response["effects"][0]["text"], "contact [MASKED] for delivery",
        "{response}"
    );

    for path in ["/value/stderr/text", "/meta/cwd"] {
        let mut changed = req.clone();
        *changed["event"]["tool"]["result"]
            .pointer_mut(path)
            .unwrap() = json!(SLOT);
        assert_eq!(run(changed, &d)["error_code"], "unsupported_pii_result");
    }
    // The two declared paths must still agree and the retained object may
    // contain risk visible only in the serialized context of the original.
    let mut changed = req.clone();
    changed["event"]["tool"]["result"]["value"]["stdout"]["text"] = json!("different");
    assert_eq!(run(changed, &d)["error_code"], "unsupported_pii_result");
    req["event"]["tool"]["result"]["value"]["stdout"]["unit"] = json!("private");
    let d = support::Directory::new(
        json!({"pii":true,"pii_pattern":r#"SENSITIVE|(?<=for delivery","unit":")private"#}),
    );
    assert_eq!(run(req, &d)["error_code"], "unsupported_pii_result");
}
