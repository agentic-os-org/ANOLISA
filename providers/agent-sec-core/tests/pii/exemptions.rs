//! Output exceptions through the public protocol and a fixture scanner.

use super::*;

const URL: &str = "https://downloads.example.com/file?token=abc-123";
const EXEMPT: &str = "mcp__files__download";

fn policy(text: &str) -> Value {
    let mut req = mask_request(text);
    req["config"]["pii"]["output_exempt_tools"] = json!([EXEMPT]);
    req["config"]["pii"]["output_exempt_url_hosts"] = json!(["downloads.example.com"]);
    req
}

fn scanner() -> support::Directory {
    support::Directory::new(json!({
        "pii":true, "pii_pattern":"(access_token|token|sig)=[a-z0-9-]+|SENSITIVE"
    }))
}

#[test]
fn exact_tools_and_hosts_are_bounded_and_validated_offline() {
    let d = scanner();
    let validate = |field: &str, value: Value| {
        let mut config = policy(URL)["config"].clone();
        config["pii"][field] = value;
        run(
            json!({"api_version":aw_provider::VERSION,"method":"validate_config",
            "request_id":"validate","config":config}),
            &d,
        )
    };
    let tools = "output_exempt_tools";
    let hosts = "output_exempt_url_hosts";
    for (field, valid) in [(tools, EXEMPT), (hosts, "downloads.example.com")] {
        for good in [json!([]), json!(vec![valid; 128])] {
            assert_eq!(validate(field, good)["status"], "ok");
        }
        for bad in [
            json!(null),
            json!(valid),
            json!([1]),
            json!([""]),
            json!(["*"]),
            json!(["a\nb"]),
            json!([" a"]),
            json!(["a b"]),
            json!(vec![valid; 129]),
        ] {
            assert_eq!(validate(field, bad)["error_code"], "invalid_config");
        }
    }
    for bad in [
        "*.example.com",
        "https://files.example",
        "user@files.example",
        "a..b",
        ".a.b",
        "a.b.",
        "-a.b",
        "a-.b",
        "a_b.c",
        "a.b:443",
        "a.b/path",
        "127.0.0.1",
        "FILES.example",
        "a.b\t",
        &format!("{}.com", "a".repeat(64)),
        &format!("{}test", "a.".repeat(125)),
    ] {
        assert_eq!(
            validate(hosts, json!([bad]))["error_code"],
            "invalid_config",
            "{bad}"
        );
    }
    for bad in ["mcp__*", "file?", "a/b", "...", "a\u{7f}", &"x".repeat(257)] {
        assert_eq!(
            validate(tools, json!([bad]))["error_code"],
            "invalid_config"
        );
    }
    assert_eq!(
        validate("output_exempt_tool", json!([]))["error_code"],
        "invalid_config"
    );
    assert!(!d.0.join("cli.pid").exists());
}

#[test]
fn exact_tool_exemption_takes_priority_over_hosts_and_preserves_admission() {
    let d = scanner();
    let mut req = policy(&format!("{URL} SENSITIVE"));
    req["event"]["tool"]["name"] = json!(EXEMPT);
    assert_eq!(
        run(req.clone(), &d)["effects"],
        json!([{"type":"observe","reason_code":"pii_tool_exempt"}])
    );
    for allowed in [json!(["observe"]), json!(["replace_result"])] {
        let mut denied = req.clone();
        denied["allowed_effects"] = allowed;
        assert_eq!(run(denied, &d)["error_code"], "effect_not_admitted");
    }
    assert!(!d.0.join("cli.pid").exists());
    let mut host_only = req.clone();
    host_only["config"]["pii"]["output_exempt_tools"] = json!([]);
    assert_eq!(
        run(host_only, &d)["effects"][0]["text"],
        format!("{URL} [MASKED]")
    );
    req["event"]["tool"]["native_name"] = json!(EXEMPT);
    for other in ["shell", "mcp__files__download_more", "MCP__files__download"] {
        req["event"]["tool"]["name"] = json!(other);
        assert_eq!(
            run(req.clone(), &d)["effects"][0]["text"],
            format!("{URL} [MASKED]")
        );
    }
}

#[test]
fn trusted_link_keeps_its_exact_query_and_adjacent_secrets_are_masked() {
    let d = scanner();
    assert_eq!(
        run(mask_request(URL), &d)["effects"][0]["type"],
        "replace_result"
    );
    assert_eq!(
        run(policy(URL), &d)["effects"][0]["reason_code"],
        "pii_pass"
    );
    for key in ["token", "access_token", "sig"] {
        let url = URL.replace("token", key);
        let text = format!("SENSITIVE {url} token=other");
        let masked = format!("[MASKED] {url} [MASKED]");
        let mut req = policy(&text);
        let result = json!({"content":[{"type":"text","text":text}],"metadata":"safe"});
        req["event"]["tool"]["result"] = result.clone();
        assert_eq!(run(req.clone(), &d)["effects"][0]["text"], masked);
        let native =
            json!({"tool_name":"mcp__files__read", "tool_input":{}, "tool_response":result});
        req["event"]["agent"]["adapter"] = json!("codex");
        req["event"]["tool"]["name"] = native["tool_name"].clone();
        req["event"]["tool"]["native_name"] = native["tool_name"].clone();
        req["event"]["tool"]["result_projection"] =
            aw_adapter::projection::project("codex", &native).unwrap();
        assert_eq!(
            run(req, &d)["effects"][0]["text"],
            result.to_string().replace(&text, &masked)
        );
    }
    let mut retained = policy(&format!("{URL} SENSITIVE"));
    retained["event"]["tool"]["result"] =
        json!({"content":format!("{URL} SENSITIVE"),"stderr":"SENSITIVE"});
    assert_eq!(run(retained, &d)["error_code"], "unsupported_pii_result");
}

#[test]
fn ascii_whitespace_delimits_downloads_across_decoded_and_serialized_projections() {
    let d = scanner();
    for separator in [" ", "\n", "\t"] {
        for secret in [false, true] {
            let text = if secret {
                format!("Report SENSITIVE{separator}{URL}{separator}end")
            } else {
                format!("Report{separator}{URL}")
            };
            let masked = text.replace("SENSITIVE", "[MASKED]");
            for shape in ["nested", "paired", "whole"] {
                let mut req = policy(&text);
                let tool = &mut req["event"]["tool"];
                let result = json!({"content":[{"type":"text","text":text}]});
                tool["result"] = result.clone();
                let mut expected = masked.clone();
                if shape == "paired" {
                    tool["result"]["copy"] = json!(text);
                    tool["result_projection"]["text_paths"] = json!(["/content/0/text", "/copy"]);
                } else if shape == "whole" {
                    tool["result_projection"]["text"] = json!(result.to_string());
                    expected = result.to_string().replace("SENSITIVE", "[MASKED]");
                }
                let effect = if secret {
                    json!({"type":"replace_result","reason_code":"pii_risk","text":expected})
                } else {
                    json!({"type":"observe","reason_code":"pii_pass"})
                };
                let reply = run(req, &d);
                assert_eq!(reply["effects"][0], effect, "{shape} {text:?}: {reply}");
            }
        }
    }
}

#[test]
fn whole_projection_restores_unchanged_links_and_rejects_modified_links() {
    let d = scanner();
    let result = json!({"link": format!("Report\n{URL}"), "note": "SENSITIVE"});
    let mut req = policy(&result.to_string());
    req["event"]["tool"]["result"] = result.clone();
    assert_eq!(
        run(req, &d)["effects"][0]["text"],
        result.to_string().replace("SENSITIVE", "[MASKED]")
    );

    let changed = json!({"link": URL.replace("abc-123", "SENSITIVE")});
    let mut req = policy(&changed.to_string());
    req["event"]["tool"]["result"] = changed;
    assert_eq!(run(req, &d)["error_code"], "unsupported_pii_result");
}

#[test]
fn marker_collisions_literal_escapes_and_non_ascii_spaces_keep_normal_scanning() {
    let d = scanner();
    for (key, value) in [("metadata", "?~url~=collision"), ("?~", "safe")] {
        let mut req = policy(URL);
        req["event"]["tool"]["result"] = json!({"text": URL, (key):value});
        assert_eq!(
            run(req, &d)["effects"][0]["text"],
            URL.replace("token=abc-123", "[MASKED]")
        );
    }
    for separator in [r"\n", r"\t", "\u{3000}", "\u{00a0}"] {
        let text = format!("Report{separator}{URL}");
        let mut req = policy(&text);
        req["event"]["tool"]["result"] = json!({"text": text});
        assert_eq!(
            run(req, &d)["effects"][0]["text"],
            text.replace("token=abc-123", "[MASKED]")
        );
    }
}

#[test]
fn untrusted_and_ambiguous_links_take_the_normal_scan_path() {
    let d = scanner();
    for text in [
        URL.replace("https:", "http:"),
        URL.replace("downloads", "user:pass@downloads"),
        URL.replace("example.com", "example.com.evil.test"),
        URL.replace("example.com", "example.com:443"),
        URL.replace("abc-123", "abc-123%ZZ"),
        format!("{URL} ?~url~=collision"),
    ] {
        assert_eq!(
            run(policy(&text), &d)["effects"][0]["text"],
            text.replace("token=abc-123", "[MASKED]")
        );
    }
    // An independent finding in the value must never be restored.
    let changed = run(policy(&URL.replace("abc-123", "SENSITIVE")), &d);
    assert_eq!(changed["error_code"], "unsupported_pii_result");
    assert!(changed.get("effects").is_none());
}

#[test]
fn neither_exception_applies_to_input_or_the_final_security_gate() {
    let d = scanner();
    for final_gate in [false, true] {
        let mut req = policy(URL);
        req["event"]["tool"]["name"] = json!(EXEMPT);
        req["allowed_effects"] = json!(["observe", "block"]);
        if final_gate {
            req["operation"] = json!("check_final_tool_output");
            req["event"]["name"] = json!("security.violation");
            req["event"]["agent"]["adapter"] = json!("deepseek-harness");
        } else {
            req["operation"] = json!("scan_tool_input");
            req["event"]["name"] = json!("tool.before");
            req["event"]["tool"]["input"] = json!({"url":URL});
        }
        assert_eq!(run(req, &d)["effects"][0]["type"], "block");
    }
}
