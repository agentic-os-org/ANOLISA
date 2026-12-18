//! Synthetic values exercise provider attribution, masking and audit together.

use std::sync::Arc;
use std::time::{Duration, Instant};

use asc_action_runtime::{AuditProjector, CapabilityExecutor, ExecutionControl};
use asc_capability_pii_scan::{
    PiiAuditProjector, PiiRuleSet, PiiScanExecutor, PiiScanOptions, PiiScanRequest, PiiScanner,
    Severity, Verdict,
};
use serde_json::json;

const ID: &str = "qwertyFixtureAlphaValue";
const SYNTHETIC_KEY: &str = "sk-abcdefghijklmnopqrstuvwxyzFixture";
// A structurally valid JWT signed with a synthetic key.
const SYNTHETIC_JWT: &str =
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.e30.y4pnSuvml8A03eqm8Uvz1gZ5ZQX_WGHDAdzFmzhAR5g";

#[test]
fn approved_names_have_exact_roles_spans_and_masks() {
    let scanner = PiiScanner::new().unwrap();
    let cases = [
        (
            &[
                "ALIBABA_CLOUD_ACCESS_KEY_ID",
                "ALIBABACLOUD_ACCESS_KEY_ID",
                "ALICLOUD_ACCESS_KEY_ID",
                "ALICLOUD_ACCESS_KEY",
                "OSS_ACCESS_KEY_ID",
                "ALIYUN_ACCESS_KEY_ID",
            ][..],
            "aliyun_access_key_id",
            "access_key_id",
            Severity::Warn,
            "qwer...[REDACTED]...alue",
        ),
        (
            &[
                "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
                "ALIBABACLOUD_ACCESS_KEY_SECRET",
                "ALICLOUD_ACCESS_KEY_SECRET",
                "ALICLOUD_SECRET_KEY",
                "OSS_ACCESS_KEY_SECRET",
                "ALIYUN_ACCESS_KEY_SECRET",
            ][..],
            "aliyun_access_key_secret",
            "access_key_secret",
            Severity::Deny,
            "[REDACTED_SECRET]",
        ),
        (
            &[
                "ALIBABA_CLOUD_SECURITY_TOKEN",
                "ALIBABACLOUD_SECURITY_TOKEN",
                "ALICLOUD_SECURITY_TOKEN",
                "ALICLOUD_ACCESS_KEY_STS_TOKEN",
                "OSS_SESSION_TOKEN",
                "OSS_SECURITY_TOKEN",
                "ALIYUN_SECURITY_TOKEN",
            ][..],
            "generic_secret_field",
            "security_token",
            Severity::Deny,
            "[REDACTED_TOKEN]",
        ),
        (
            &["ALIBABA_CLOUD_BEARER_TOKEN"][..],
            "bearer_token",
            "bearer_token",
            Severity::Deny,
            "[REDACTED_TOKEN]",
        ),
        (
            &["DASHSCOPE_API_KEY"][..],
            "api_key",
            "model_studio_api_key",
            Severity::Deny,
            "[REDACTED_API_KEY]",
        ),
    ];
    for (names, kind, role, severity, mask) in cases {
        for name in names {
            for (prefix, suffix) in [
                (format!("{name}="), ""),
                (format!("中文🙂 export {name} \t= \t\""), "\""),
                (format!("export {name}='"), "'"),
            ] {
                let text = format!("{prefix}{ID}{suffix}");
                let report = scanner
                    .scan(
                        &text,
                        &PiiScanOptions {
                            redact_output: true,
                            raw_evidence: true,
                            ..Default::default()
                        },
                    )
                    .unwrap();
                assert_eq!(report.summary.total, 1, "{text}: {:?}", report.findings);
                let finding = &report.findings[0];
                assert_eq!(finding.pii_type, kind, "{name}");
                assert_eq!(finding.severity, severity, "{name}");
                assert_eq!(finding.metadata["provider"], "alibaba_cloud");
                assert_eq!(finding.metadata["credential_kind"], role);
                assert_eq!(finding.raw_evidence.as_deref(), Some(ID));
                assert_eq!(finding.evidence_redacted, mask);
                assert_eq!(finding.span.start, prefix.chars().count());
                assert_eq!(
                    finding.span.end,
                    prefix.chars().count() + ID.chars().count()
                );
                assert_eq!(
                    report.redacted_text.unwrap(),
                    format!("{prefix}{mask}{suffix}")
                );
            }
        }
    }
}

#[test]
fn filtered_values_do_not_fall_back_to_the_same_generic_assignment() {
    let scanner = PiiScanner::new().unwrap();
    for rhs in [
        "your_access_key_secret",
        "$SYNTHETIC_SECRET",
        "\"${SYNTHETIC_SECRET}\"",
        "'<your_access_key_secret>'",
        "<your_access_key_secret>",
        "\"\"",
        "\"   \"",
    ] {
        let text = format!("ALIBABA_CLOUD_ACCESS_KEY_SECRET={rhs}");
        let report = scanner.scan(&text, &PiiScanOptions::default()).unwrap();
        assert_eq!(
            report.verdict,
            Verdict::Pass,
            "{text}: {:?}",
            report.findings
        );
    }
    for name in [
        "OTHER_ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET_EXTRA",
        "alibaba_cloud_access_key_secret",
        "éALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "中ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "$env:ALIBABA_CLOUD_ACCESS_KEY_SECRET",
    ] {
        let report = scanner
            .scan(&format!("{name}={ID}"), &PiiScanOptions::default())
            .unwrap();
        assert!(
            report
                .findings
                .iter()
                .all(|f| !f.metadata.contains_key("provider")),
            "{name}"
        );
    }
    let report = scanner
        .scan(
            "DASHSCOPE_API_KEY=has-test-example-inside-key",
            &PiiScanOptions::default(),
        )
        .unwrap();
    assert_eq!(report.findings[0].pii_type, "api_key");
    assert_eq!(report.findings[0].evidence_redacted, "[REDACTED_API_KEY]");
}

#[test]
fn dashscope_replaces_token_prefix_and_sts_retains_independent_jwt_in_audit() {
    let executor = PiiScanExecutor::new(Arc::new(PiiRuleSet::builtin().unwrap()));
    let request = PiiScanRequest {
        text: format!("DASHSCOPE_API_KEY=\"{SYNTHETIC_KEY}\"\nOSS_SESSION_TOKEN={SYNTHETIC_JWT}"),
        options: PiiScanOptions {
            redact_output: true,
            raw_evidence: true,
            ..Default::default()
        },
        agent_name: None,
    };
    let mut outcome = executor.execute(
        &ExecutionControl {
            deadline: Instant::now() + Duration::from_secs(30),
            cancelled: false,
        },
        &request,
    );
    assert!(outcome.success);
    assert_eq!(outcome.data["summary"]["total"], 3);
    assert_eq!(
        outcome.data["redacted_text"],
        "DASHSCOPE_API_KEY=\"[REDACTED_API_KEY]\"\nOSS_SESSION_TOKEN=[REDACTED_TOKEN]"
    );
    let findings = outcome.data["findings"].as_array().unwrap();
    assert_eq!(findings[0]["type"], "api_key");
    assert_eq!(
        findings[0]["metadata"]["credential_kind"],
        "model_studio_api_key"
    );
    assert_eq!(findings[0]["evidence_redacted"], "[REDACTED_API_KEY]");
    assert_eq!(findings[1]["type"], "generic_secret_field");
    assert_eq!(findings[1]["metadata"]["credential_kind"], "security_token");
    assert_eq!(findings[1]["evidence_redacted"], "[REDACTED_TOKEN]");
    assert_eq!(findings[2]["type"], "jwt");
    assert!(
        findings[2]["evidence_redacted"]
            .as_str()
            .unwrap()
            .contains("...[REDACTED]...")
    );

    let audit = PiiAuditProjector.project(&request, &outcome).into_details();
    let kept = audit["result"]["findings"].as_array().unwrap();
    assert_eq!(
        kept[0]["metadata"]["credential_kind"],
        "model_studio_api_key"
    );
    assert_eq!(kept[1]["metadata"]["provider"], "alibaba_cloud");
    assert_eq!(kept[1]["metadata"]["credential_kind"], "security_token");
    assert!(kept[2]["metadata"].get("provider").is_none());
    let audit_text = serde_json::to_string(&audit).unwrap();
    for forbidden in [
        SYNTHETIC_KEY,
        SYNTHETIC_JWT,
        "raw_evidence",
        "redacted_text",
    ] {
        assert!(!audit_text.contains(forbidden));
    }
    let tampered = outcome.data.get_mut("findings").unwrap();
    tampered[0]["metadata"]["credential_kind"] = json!("security_token");
    tampered[1]["metadata"]["provider"] = json!("untrusted-provider");
    tampered[2]["metadata"]["provider"] = json!("alibaba_cloud");
    tampered[2]["metadata"]["credential_kind"] = json!("unknown-kind");
    let audit = PiiAuditProjector.project(&request, &outcome).into_details();
    for finding in audit["result"]["findings"].as_array().unwrap() {
        assert!(finding["metadata"].get("provider").is_none());
        assert!(finding["metadata"].get("credential_kind").is_none());
    }
}

#[test]
fn long_unfinished_assignment_does_not_consume_the_next_line() {
    let scanner = PiiScanner::new().unwrap();
    let text = format!(
        "OSS_SESSION_TOKEN=\"{}\nOSS_SESSION_TOKEN={ID}",
        "nonmatching".repeat(8192)
    );
    let report = scanner
        .scan(
            &text,
            &PiiScanOptions {
                redact_output: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(report.summary.total, 1);
    assert_eq!(report.findings[0].evidence_redacted, "[REDACTED_TOKEN]");
    assert!(
        report
            .redacted_text
            .unwrap()
            .ends_with("OSS_SESSION_TOKEN=[REDACTED_TOKEN]")
    );
}

#[test]
fn shorter_token_prefix_match_does_not_duplicate_the_dashscope_assignment() {
    let text = format!("DASHSCOPE_API_KEY=\"{SYNTHETIC_KEY}-=\"");
    let report = PiiScanner::new()
        .unwrap()
        .scan(
            &text,
            &PiiScanOptions {
                redact_output: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(report.summary.total, 1);
    assert_eq!(report.findings[0].metadata["provider"], "alibaba_cloud");
    assert_eq!(report.findings[0].span.end, text.len() - 1);
    assert_eq!(
        report.redacted_text.as_deref(),
        Some("DASHSCOPE_API_KEY=\"[REDACTED_API_KEY]\"")
    );
}
