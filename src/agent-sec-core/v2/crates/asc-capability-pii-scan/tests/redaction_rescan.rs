//! Assignment masks must survive the provider's second scan.

use asc_capability_pii_scan::{PiiScanOptions, PiiScanner, Verdict};

#[test]
fn masked_assignments_pass_a_second_scan() {
    let scanner = PiiScanner::new().unwrap();
    let options = PiiScanOptions {
        redact_output: true,
        ..Default::default()
    };
    for (input, masked) in [
        ("token=abcdefgh12345678", "token=[REDACTED]"),
        ("CLIENT_SECRET=abcdefgh12345678", "CLIENT_SECRET=[REDACTED]"),
        ("token=abcdefgh123456789", "token=abcd...[REDACTED]...6789"),
        (
            "password='abcdefgh123456789'",
            "password='abc...[REDACTED]...789'",
        ),
        (
            "api_key=甲乙丙丁abcdefghijk1234",
            "api_key=甲乙丙丁...[REDACTED]...1234",
        ),
        (
            "DASHSCOPE_API_KEY=sk-abcdefgh12345678",
            "DASHSCOPE_API_KEY=[REDACTED_API_KEY]",
        ),
        (
            r#"{"text":"DASHSCOPE_API_KEY=sk-abcdefgh12345678","state":"success"}"#,
            r#"{"text":"DASHSCOPE_API_KEY=[REDACTED_API_KEY]","state":"success"}"#,
        ),
        (
            r#"["OSS_SESSION_TOKEN=abcdefgh12345678"]"#,
            r#"["OSS_SESSION_TOKEN=[REDACTED_TOKEN]"]"#,
        ),
        (
            r#"{"text":"ALIBABA_CLOUD_ACCESS_KEY_SECRET=abcdefgh12345678"}"#,
            r#"{"text":"ALIBABA_CLOUD_ACCESS_KEY_SECRET=[REDACTED_SECRET]"}"#,
        ),
        (
            "OSS_SESSION_TOKEN=abcdefgh12345678",
            "OSS_SESSION_TOKEN=[REDACTED_TOKEN]",
        ),
        (
            "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAI5tabcdefgh123456",
            "ALIBABA_CLOUD_ACCESS_KEY_ID=LTAI...[REDACTED]...3456",
        ),
        (
            "accessKeySecret=abcdefgh12345678",
            "accessKeySecret=[REDACTED_SECRET]",
        ),
        (
            "start\ntoken=abcdefghijkl\nend",
            "start\ntoken=[REDACTED]\nend",
        ),
    ] {
        let first = scanner.scan(input, &options).unwrap();
        assert_eq!(first.redacted_text.as_deref(), Some(masked), "{input}");
        let second = scanner.scan(masked, &options).unwrap();
        assert_eq!(second.verdict, Verdict::Pass, "{masked}");
        assert_eq!(second.redacted_text.as_deref(), Some(masked));
    }
    for input in ["token=abcdefghi", "token=abcdefghijk"] {
        assert_eq!(
            scanner.scan(input, &options).unwrap().verdict,
            Verdict::Pass
        );
    }
}

#[test]
fn only_complete_builtin_masks_are_exempt() {
    let scanner = PiiScanner::new().unwrap();
    let options = PiiScanOptions::default();
    for mask in [
        "[REDACTED]",
        "[REDACTED_API_KEY]",
        "[REDACTED_TOKEN]",
        "[REDACTED_SECRET]",
        "[REDACTED_PRIVATE_KEY]",
        "[REDACTED_CARD]",
        "[REDACTED_CARD:1234]",
        "[REDACTED_CARD:１２３４]",
        "[REDACTED_PHONE]",
        "[REDACTED_EMAIL]",
        "[REDACTED_CN_ID]",
        "abcd...[REDACTED]...5678",
    ] {
        for name in ["token", "OSS_SESSION_TOKEN"] {
            let input = format!("{name}=\"{mask}\"");
            assert_eq!(
                scanner.scan(&input, &options).unwrap().verdict,
                Verdict::Pass,
                "{input}"
            );
        }
    }
    for input in [
        "token=abcdefgh12345678[REDACTED]",
        "token=sk-live-real12345678[REDACTED]",
        "token=[REDACTED]abcdefgh12345678",
        "DASHSCOPE_API_KEY=\"[REDACTED_API_KEY]sk-abcdefgh12345678\"",
        "OSS_SESSION_TOKEN=[REDACTED_TOKEN]abcdefgh12345678",
        r#"{"text":"OSS_SESSION_TOKEN=[REDACTED_TOKEN]abcdefgh12345678"}"#,
        "token=abcdefghij...[REDACTED]...1234567890",
        "token=abcdefghij...[REDACTED]...123456789012345678901234567890",
        "token=😀😀😀😀...[REDACTED]...12345",
        "token=abcde...[REDACTED]...1234",
        "token=abcd...[REDACTED]...12345",
        "token=[REDACTED_CARD:12a4]",
        "token=[REDACTED_CARD:12345]",
        "token=[REDACTED_OTHER]",
        "token=[redacted_token]",
        "token=[REDACTED_TOKEN]\npassword=abcdefgh12345678",
    ] {
        assert_eq!(
            scanner.scan(input, &options).unwrap().verdict,
            Verdict::Deny,
            "{input}"
        );
    }
}
