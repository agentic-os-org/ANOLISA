//! HTTP(S) URL userinfo credentials are `api_key` findings covering only the
//! password, so redaction preserves the scheme, user, host, port and target.

use asc_capability_pii_scan::{PiiScanOptions, PiiScanner, Severity, Verdict};

fn scan_redacted(scanner: &PiiScanner, text: &str) -> asc_capability_pii_scan::PiiScanReport {
    scanner
        .scan(
            text,
            &PiiScanOptions {
                raw_evidence: true,
                redact_output: true,
                ..Default::default()
            },
        )
        .unwrap()
}

#[test]
fn url_userinfo_password_is_classified_and_redacted() {
    let scanner = PiiScanner::new().unwrap();
    for (text, password, expected_redacted) in [
        (
            "https://admin:s3cr3tpassw0rd@db.internal.example/prod",
            "s3cr3tpassw0rd",
            "https://admin:[REDACTED]@db.internal.example/prod",
        ),
        (
            "https://admin:s3cr3tpassw0rd@db.company.cn:5432/prod?ssl=true",
            "s3cr3tpassw0rd",
            "https://admin:[REDACTED]@db.company.cn:5432/prod?ssl=true",
        ),
        (
            "http://user:shortpw@10.0.0.1:8080/app",
            "shortpw",
            "http://user:[REDACTED]@10.0.0.1:8080/app",
        ),
        (
            "http://admin:longpostgrespassword@redis:6379/0",
            "longpostgrespassword",
            "http://admin:long...[REDACTED]...word@redis:6379/0",
        ),
        (
            "HTTPS://deploy:SuperSecret99LongToken@registry.company.cn/v2/",
            "SuperSecret99LongToken",
            "HTTPS://deploy:Supe...[REDACTED]...oken@registry.company.cn/v2/",
        ),
        (
            "https://svc:part1:part2:part3@api.internal:8443/v1",
            "part1:part2:part3",
            "https://svc:part...[REDACTED]...art3@api.internal:8443/v1",
        ),
        (
            "https://admin:p%40ss%3Aw0rd123@db.company.cn/status",
            "p%40ss%3Aw0rd123",
            "https://admin:[REDACTED]@db.company.cn/status",
        ),
        (
            "https://admin:s3cr3tpassw0rd@[2001:db8::1]:8443/prod",
            "s3cr3tpassw0rd",
            "https://admin:[REDACTED]@[2001:db8::1]:8443/prod",
        ),
        (
            "访问 \"https://admin:s3cr3tpassw0rd@db.company.cn/prod\" 失败",
            "s3cr3tpassw0rd",
            "访问 \"https://admin:[REDACTED]@db.company.cn/prod\" 失败",
        ),
        (
            "http://foo:https://admin:s3cr3tpassw0rd@db.company.cn/prod",
            "s3cr3tpassw0rd",
            "http://foo:https://admin:[REDACTED]@db.company.cn/prod",
        ),
    ] {
        let report = scan_redacted(&scanner, text);
        assert_eq!(report.verdict, Verdict::Deny, "{text}");
        assert_eq!(report.findings.len(), 1, "{text}");
        let finding = &report.findings[0];
        assert_eq!(finding.pii_type, "api_key");
        assert_eq!(finding.severity, Severity::Deny);
        assert_eq!(finding.raw_evidence.as_deref(), Some(password));
        assert_eq!(
            finding.metadata.get("pattern").and_then(|v| v.as_str()),
            Some("url_userinfo")
        );
        let start = text[..text.find(password).unwrap()].chars().count();
        let end = start + password.chars().count();
        assert_eq!((finding.span.start, finding.span.end), (start, end));
        assert_eq!(report.redacted_text.as_deref(), Some(expected_redacted));
        assert!(
            !report.redacted_text.as_deref().unwrap().contains(password),
            "{text}"
        );
        assert_eq!(report.summary.by_type.get("api_key"), Some(&1), "{text}");
        assert!(!report.summary.by_type.contains_key("email"), "{text}");
    }
}

#[test]
fn url_userinfo_suppresses_the_spurious_email_across_the_delimiter() {
    let scanner = PiiScanner::new().unwrap();
    let text = "https://admin:s3cr3tpassw0rd@db.company.cn:5432/prod?ssl=true";
    let report = scan_redacted(&scanner, text);
    assert_eq!(report.findings.len(), 1);
    assert_eq!(report.findings[0].pii_type, "api_key");

    let text = "reach ops@company.cn via https://admin:s3cr3tpassw0rd@db.company.cn/prod";
    let report = scan_redacted(&scanner, text);
    let kinds: Vec<_> = report
        .findings
        .iter()
        .map(|f| f.pii_type.as_str())
        .collect();
    assert_eq!(kinds, ["email", "api_key"]);
    assert_eq!(
        report.redacted_text.as_deref(),
        Some("reach o***@company.cn via https://admin:[REDACTED]@db.company.cn/prod")
    );
}

#[test]
fn ordinary_urls_and_addresses_are_not_userinfo_credentials() {
    let scanner = PiiScanner::new().unwrap();
    for text in [
        "https://example.com/path?next=https://other.cn/start",
        "https://user@github.com/org/repo",
        "https://user:@db.company.cn/prod",
        "https://:pass@db.company.cn/prod",
        "https://user:pass@/prod",
        "https://user:pass@",
        "https://db.company.cn/@alice",
        "ssh://git@github.com:22/org/repo.git",
        "git@github.com:org/repo.git",
        "foohttps://user:pass@db.company.cn/prod",
        "https://user:pass@[not-an-ip]/prod",
        "http://user:pass@:8080/prod",
        "https://db.company.cn/users?email=ops@company.cn",
    ] {
        let report = scan_redacted(&scanner, text);
        assert!(
            report.findings.iter().all(|f| f.pii_type != "api_key"),
            "{text}: {:?}",
            report.findings
        );
    }
}

#[test]
fn every_url_in_one_input_keeps_its_own_password_span() {
    let scanner = PiiScanner::new().unwrap();
    let text =
        "a=https://u1:firstpassword@a.company.cn/x b=http://u2:secondpassword@b.company.cn:8080/y";
    let report = scan_redacted(&scanner, text);
    assert_eq!(report.verdict, Verdict::Deny);
    assert_eq!(report.findings.len(), 2);
    for (finding, password) in report
        .findings
        .iter()
        .zip(["firstpassword", "secondpassword"])
    {
        assert_eq!(finding.raw_evidence.as_deref(), Some(password));
    }
    assert_eq!(
        report.redacted_text.as_deref(),
        Some("a=https://u1:[REDACTED]@a.company.cn/x b=http://u2:[REDACTED]@b.company.cn:8080/y")
    );
}

#[test]
fn urls_touching_prose_or_other_urls_keep_their_own_passwords() {
    let scanner = PiiScanner::new().unwrap();
    let text = "打开https://u1:firstpassword@a.company.cn/x，再打开https://u2:secondpassword@b.company.cn/y";
    let report = scan_redacted(&scanner, text);
    assert_eq!(report.findings.len(), 2);
    assert_eq!(
        report.findings[0].raw_evidence.as_deref(),
        Some("firstpassword")
    );
    assert_eq!(
        report.findings[1].raw_evidence.as_deref(),
        Some("secondpassword")
    );
    assert_eq!(
        report.redacted_text.as_deref(),
        Some(
            "打开https://u1:[REDACTED]@a.company.cn/x，再打开https://u2:[REDACTED]@b.company.cn/y"
        )
    );
}
