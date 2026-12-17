//! URL userinfo credentials must be detected without rewriting ordinary URL parts.

use asc_capability_pii_scan::{PiiScanOptions, PiiScanner, Severity, Verdict};

#[test]
fn url_userinfo_passwords_are_api_key_findings_and_are_masked() {
    let scanner = PiiScanner::new().unwrap();
    for (url, password) in [
        (
            "https://admin:correct-horse-battery-staple@db.internal.example/prod",
            "correct-horse-battery-staple",
        ),
        (
            "http://user:correct-horse-battery-staple@example.com/path",
            "correct-horse-battery-staple",
        ),
        (
            "HTTP://user:correct-horse-battery-staple@example.com/path",
            "correct-horse-battery-staple",
        ),
    ] {
        let report = scanner
            .scan(
                url,
                &PiiScanOptions {
                    raw_evidence: true,
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.verdict, Verdict::Deny, "{url}");
        assert_eq!(report.findings.len(), 1, "{url}");
        let finding = &report.findings[0];
        assert_eq!(finding.pii_type, "api_key", "{url}");
        assert_eq!(finding.category, "credential", "{url}");
        assert_eq!(finding.severity, Severity::Deny, "{url}");
        assert_eq!(finding.metadata["pattern"], "url_userinfo", "{url}");
        assert_eq!(finding.raw_evidence.as_deref(), Some(password), "{url}");
        let start = url.find(password).unwrap();
        assert_eq!(
            (finding.span.start, finding.span.end),
            (
                url[..start].chars().count(),
                url[..start + password.len()].chars().count()
            ),
            "{url}"
        );
        let redacted = report.redacted_text.unwrap();
        assert!(!redacted.contains(password), "{url}");
        assert!(redacted.contains("[REDACTED]"), "{url}");
        assert!(redacted.starts_with(&url[..start]), "{url}");
        assert!(redacted.ends_with(&url[start + password.len()..]), "{url}");
    }
}

#[test]
fn ordinary_urls_are_preserved_without_findings() {
    let scanner = PiiScanner::new().unwrap();
    for url in [
        "https://db.internal.example:443/prod",
        "https://example.com/path?q=hello",
        "https://example.com/user@host",
        "http://example.com",
    ] {
        let report = scanner
            .scan(
                url,
                &PiiScanOptions {
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.verdict, Verdict::Pass, "{url}");
        assert!(report.findings.is_empty(), "{url}");
        assert_eq!(report.redacted_text.as_deref(), Some(url), "{url}");
    }
}
