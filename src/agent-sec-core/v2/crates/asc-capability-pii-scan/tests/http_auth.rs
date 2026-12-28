//! Synthetic HTTP credentials exercise the scanner verdict independently of masking.

use asc_capability_pii_scan::{CoverageStatus, PiiScanOptions, PiiScanner, Severity, Verdict};

fn check(scanner: &PiiScanner, prefix: &str, value: &str, suffix: &str) {
    let text = format!("{prefix}{value}{suffix}");
    let plain = scanner.scan(&text, &PiiScanOptions::default()).unwrap();
    assert_eq!(plain.summary.coverage.status, CoverageStatus::Complete);
    assert_eq!(plain.verdict, Verdict::Deny, "{text}");
    assert_eq!(plain.findings.len(), 1, "{text}");
    let finding = &plain.findings[0];
    assert_eq!(finding.pii_type, "bearer_token");
    assert_eq!(finding.category, "credential");
    assert_eq!(finding.severity, Severity::Deny);
    assert_eq!(finding.span.start, prefix.chars().count());
    assert_eq!(
        finding.span.end,
        prefix.chars().count() + value.chars().count()
    );
    assert_eq!(finding.evidence_redacted, "[REDACTED_TOKEN]");
    assert!(finding.raw_evidence.is_none());
    let masked = scanner
        .scan(
            &text,
            &PiiScanOptions {
                redact_output: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(masked.verdict, plain.verdict);
    assert_eq!(masked.findings, plain.findings);
    assert_eq!(
        masked.redacted_text.unwrap(),
        format!("{prefix}[REDACTED_TOKEN]{suffix}")
    );
}

#[test]
fn credentials_are_found_in_headers_json_and_curl() {
    let scanner = PiiScanner::new().unwrap();
    for (scheme, value) in [
        ("Basic", "dTpw"),
        ("Basic", "dXNlcjpwYXNz"),
        ("Basic", "dXNlcjpzeW50aGV0aWMtcGFzc3dvcmQtZm9yLXRlc3Rpbmc="),
        (
            "Digest",
            r#"username="a, b", realm="local", nonce="xyz", uri="/", response="1234abcd""#,
        ),
        ("Negotiate", "c3ludGhldGljLW5lZ290aWF0ZS1wYXlsb2Fk"),
    ] {
        check(&scanner, &format!("Authorization: {scheme} "), value, "");
        check(
            &scanner,
            &format!("Proxy-Authorization: {scheme} "),
            value,
            "",
        );
        check(
            &scanner,
            &format!(r#"{{"authorization": "{scheme} "#),
            &value.replace('"', r#"\""#),
            r#""}"#,
        );
        check(
            &scanner,
            &format!("curl -H 'Authorization: {scheme} "),
            value,
            "' -v",
        );
    }
}

#[test]
fn delimiters_and_escaped_digest_values_preserve_surrounding_fields() {
    let scanner = PiiScanner::new().unwrap();
    for (prefix, value, suffix) in [
        ("请求 aUtHoRiZaTiOn\t：bAsIc\t", "dXNlcjpwYXNzd29yZA", " ok"),
        (
            "  'Proxy-Authorization' : 'NEGOTIATE ",
            "YIIF+wAB/Ag=",
            "' # yaml",
        ),
        (
            "log authorization=\"Basic ",
            "dXNlcjpwYXNzd29yZA==",
            "\" status=200",
        ),
        (
            "Proxy-Authorization: dIGEst\t",
            r#"username = "a\"b", qop=auth, nc=00000001"#,
            ", status=200",
        ),
        (
            r#"curl -H "Authorization: Digest "#,
            r#"realm=\"x\", username=\"a\\\"b\", response=\"abc123\""#,
            "\" -v",
        ),
        (
            "Authorization: Digest ",
            "username*=UTF-8''a%20b, response=abc123",
            "\r\n",
        ),
    ] {
        check(&scanner, prefix, value, suffix);
    }
}

#[test]
fn prose_placeholders_and_non_headers_are_not_credentials() {
    let scanner = PiiScanner::new().unwrap();
    for text in [
        "basic authentication is enabled",
        "digest summary of report",
        "negotiate terms",
        "Basic dXNlcjpwYXNz",
        "Negotiate YIIF+wAB/Ag=",
        "Digest username=\"reader\"",
        "X-Authorization: Basic dTpw",
        "Not-Proxy-Authorization: Basic dTpw",
        "no_authorization: Basic dTpw",
        "Authorization:",
        "Authorization: Basic",
        "Authorization: Basic \r\ndTpw",
        "Authorization:\nNegotiate YWJjZGVmZ2g=",
        "Authorization: Basic authentication is optional",
        "Authorization: Basic dXNlcg==",
        "Authorization: Basic dTpw_invalid",
        "Authorization: Basic dTpw===",
        "Authorization: Basic <base64>",
        "Authorization: Basic ****",
        "Authorization: Digest authentication",
        "Authorization: Digest realm=\"local\"",
        "Authorization: Digest username=\"\"",
        "Authorization: Digest username=\"placeholder\"",
        "Authorization: Digest response=\"<response>\"",
        "Authorization: Digest username=\"unterminated",
        "Authorization: Negotiate with the proxy",
        "Authorization: Negotiate Kerberos",
        "Authorization: Negotiate REDACTED",
        "Authorization: Negotiate XXXXXXXX",
        "Authorization: Negotiate 00000000",
        "Authorization: Negotiate",
        "Authorization: Digest",
        "Authorization: Basic dTpwé",
        "Authorization: Negotiate $TOKEN",
        "Authorization: Bearer short",
    ] {
        let report = scanner.scan(text, &PiiScanOptions::default()).unwrap();
        assert_eq!(report.verdict, Verdict::Pass, "{text}");
        assert!(report.findings.is_empty(), "{text}");
    }
}

#[test]
fn malformed_digest_does_not_hide_later_headers_or_change_bearer() {
    let scanner = PiiScanner::new().unwrap();
    let prefix = "Authorization: Digest username=\"".to_owned() + &"a".repeat(65_536);
    let text = format!("{prefix}\r\nAuthorization: Basic dTpw\nBearer abcdefghijklmnop");
    let report = scanner
        .scan(
            &text,
            &PiiScanOptions {
                redact_output: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    assert_eq!(report.summary.by_type["bearer_token"], 2);
    assert_eq!(
        report.redacted_text.unwrap(),
        format!(
            "{prefix}\r\nAuthorization: Basic [REDACTED_TOKEN]\nBearer abcd...[REDACTED]...mnop"
        )
    );
}
