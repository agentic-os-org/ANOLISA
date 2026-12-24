//! Labeled synthetic positives and hard negatives for the supported detector scope.

use asc_capability_pii_scan::{CoverageStatus, PiiScanOptions, PiiScanner, Verdict};
use base64::{Engine as _, engine::general_purpose::URL_SAFE_NO_PAD};

// HMAC-SHA256 signed with the synthetic key "independent-review-synthetic-key"; no live secret.
const EMPTY_CLAIMS_JWT: &str =
    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.e30.y4pnSuvml8A03eqm8Uvz1gZ5ZQX_WGHDAdzFmzhAR5g";

#[test]
fn negative_context_requires_whole_words_and_preserves_fixture_markers() {
    let scanner = PiiScanner::new().unwrap();
    for (context, confidence) in [
        ("", 0.78),
        ("latest", 0.78),
        ("greatest", 0.78),
        ("contest", 0.78),
        ("protest", 0.78),
        ("testing", 0.78),
        ("examples", 0.78),
        ("test_data", 0.78),
        ("_test", 0.78),
        ("test123", 0.78),
        ("123test", 0.78),
        ("中文test", 0.78),
        ("test中文", 0.78),
        ("test", 0.43),
        ("EXAMPLE", 0.43),
        ("(dummy)", 0.43),
        ("sample", 0.43),
        ("test-only", 0.43),
        ("sample-data", 0.43),
        ("test\u{301}", 0.43),
        ("\u{1e4d0}test", 0.43), // Unassigned in the frozen Unicode 14 word class.
        ("host.invalidsuffix", 0.43),
        ("api-key", 0.90),
        ("test api-key", 0.55),
    ] {
        for text in [
            format!("{context} 13812345678"),
            format!("13812345678 {context}"),
        ] {
            assert_phone_score(&scanner, &text, confidence);
        }
    }
}

#[test]
fn negative_context_keeps_original_boundaries_at_window_edges() {
    let scanner = PiiScanner::new().unwrap();
    for (text, confidence) in [
        (format!("latest{}13812345678", ".".repeat(60)), 0.78),
        (format!("🙂latest{}13812345678", ".".repeat(60)), 0.78),
        (format!("13812345678{}testing", ".".repeat(60)), 0.78),
        (format!(" test{}13812345678", ".".repeat(60)), 0.43),
        (format!("test{}13812345678", ".".repeat(60)), 0.43),
        (format!("test{}13812345678", ".".repeat(61)), 0.78),
        (format!("13812345678{}test ", ".".repeat(60)), 0.43),
        (format!("13812345678{}test", ".".repeat(61)), 0.78),
    ] {
        assert_phone_score(&scanner, &text, confidence);
    }
}

fn assert_phone_score(scanner: &PiiScanner, text: &str, confidence: f64) {
    for include_low_confidence in [false, true] {
        let report = scanner
            .scan(
                text,
                &PiiScanOptions {
                    include_low_confidence,
                    raw_evidence: true,
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        let visible = include_low_confidence || confidence >= 0.5;
        assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
        assert_eq!(report.findings.len(), usize::from(visible), "{text}");
        assert_eq!(
            report.verdict,
            if visible {
                Verdict::Warn
            } else {
                Verdict::Pass
            }
        );
        if visible {
            let finding = &report.findings[0];
            assert_eq!(finding.pii_type, "phone_cn");
            assert!((finding.confidence - confidence).abs() < 1e-9, "{text}");
            assert_eq!(finding.raw_evidence.as_deref(), Some("13812345678"));
            let start = text[..text.find("13812345678").unwrap()].chars().count();
            assert_eq!((finding.span.start, finding.span.end), (start, start + 11));
        }
        assert_eq!(
            report.redacted_text.unwrap(),
            if visible {
                text.replace("13812345678", "138****5678")
            } else {
                text.into()
            },
            "{text}"
        );
    }
}

#[test]
fn negative_context_scoring_preserves_type_validation_and_exemptions() {
    let scanner = PiiScanner::new().unwrap();
    for (kind, value, base, penalty) in [
        ("credit_card", "4111111111111111", 0.92, 0.35),
        ("cn_id", "11010519491231002X", 0.93, 0.35),
        ("api_key", "sk-abcdefghijklmnopqrstuvwxyz123456", 0.86, 0.35),
        ("email", "alice@company.cn", 0.82, 0.0),
        ("email", "alice@example.com", 0.35, 0.0),
        (
            "private_key",
            "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----",
            1.0,
            0.0,
        ),
    ] {
        for (context, expected) in [("latest", base), ("test-only", base - penalty)] {
            let report = scanner
                .scan(
                    &format!("{context} {value}"),
                    &PiiScanOptions {
                        include_low_confidence: true,
                        ..Default::default()
                    },
                )
                .unwrap();
            let finding = report.findings.iter().find(|f| f.pii_type == kind).unwrap();
            assert!(
                (finding.confidence - expected).abs() < 1e-9,
                "{kind}: {context}"
            );
        }
    }
    let report = scanner
        .scan(
            "sk-test9876543210ZYXWVUTSRQPONMLKJIHGFEDCBA",
            &PiiScanOptions::default(),
        )
        .unwrap();
    assert_eq!(report.findings.len(), 1);
    assert_eq!(report.findings[0].pii_type, "api_key");
    assert!((report.findings[0].confidence - 0.86).abs() < 1e-9);
    assert_eq!(report.verdict, Verdict::Deny);
    let report = scanner
        .scan(
            "accessKeySecret=abcdefghijklmnopqrstuvwxyz123456\nid=LTAI5tQnKxExampleToken12",
            &PiiScanOptions::default(),
        )
        .unwrap();
    assert_eq!(report.findings.len(), 1);
    let finding = &report.findings[0];
    assert_eq!(finding.pii_type, "generic_secret_field");
    assert!((finding.confidence - 0.94).abs() < 1e-9);
    assert_eq!(finding.evidence_redacted, "[REDACTED_SECRET]");
    assert_eq!(report.verdict, Verdict::Deny);
}

#[test]
fn credit_card_structure_and_complete_spans() {
    let corpus: serde_json::Value =
        serde_json::from_str(include_str!("fixtures/credit_cards.json")).unwrap();
    let scanner = PiiScanner::new().unwrap();
    for case in corpus["cases"]
        .as_array()
        .unwrap()
        .iter()
        .chain(corpus["v2_cases"].as_array().unwrap())
    {
        let text = case["text"].as_str().unwrap();
        let report = scanner
            .scan(
                text,
                &PiiScanOptions {
                    raw_evidence: true,
                    redact_output: true,
                    include_low_confidence: true,
                    ..Default::default()
                },
            )
            .unwrap();
        let cards: Vec<_> = report
            .findings
            .iter()
            .filter(|f| f.pii_type == "credit_card")
            .collect();
        let actual: Vec<_> = cards
            .iter()
            .map(|f| f.raw_evidence.as_deref().unwrap())
            .collect();
        let expected: Vec<_> = case["cards"]
            .as_array()
            .unwrap()
            .iter()
            .map(|v| v.as_str().unwrap())
            .collect();
        assert_eq!(actual, expected, "{}", case["id"]);
        for card in cards {
            let value: String = text
                .chars()
                .skip(card.span.start)
                .take(card.span.end - card.span.start)
                .collect();
            assert_eq!(Some(value.as_str()), card.raw_evidence.as_deref());
        }
        assert_eq!(
            report.redacted_text.as_deref(),
            case["redacted_text"].as_str(),
            "{}",
            case["id"]
        );
        assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    }
}

#[test]
fn repeated_grouped_cards_and_phones_are_redacted_throughout_the_input() {
    let scanner = PiiScanner::new().unwrap();
    let sample = "card 4111 1111 1111 1111 13800138000 ";
    let masked = "card [REDACTED_CARD:1111] 138****8000 ";
    for size in [8192, 32768] {
        let count = size / sample.len();
        let padding = ".".repeat(size % sample.len());
        let text = sample.repeat(count) + &padding;
        let report = scanner
            .scan(
                &text,
                &PiiScanOptions {
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(
            report.redacted_text.unwrap(),
            masked.repeat(count) + &padding
        );
    }
}

#[test]
fn long_invalid_card_expression_preserves_later_card() {
    let text = format!(
        "{}4111111111111111; card-4111111111111111",
        "1-".repeat(50_000)
    );
    let report = PiiScanner::new()
        .unwrap()
        .scan(
            &text,
            &PiiScanOptions {
                raw_evidence: true,
                redact_output: true,
                ..Default::default()
            },
        )
        .unwrap();
    let cards: Vec<_> = report
        .findings
        .iter()
        .filter(|f| f.pii_type == "credit_card")
        .collect();
    assert_eq!(cards.len(), 1);
    assert_eq!(
        (cards[0].span.start, cards[0].span.end),
        (text.len() - 16, text.len())
    );
    assert_eq!(
        report.redacted_text.unwrap(),
        format!("{}[REDACTED_CARD:1111]", &text[..text.len() - 16])
    );
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
}

#[test]
fn email_sentence_boundaries_preserve_spans_and_punctuation() {
    let scanner = PiiScanner::new().unwrap();
    let mut suffixes: Vec<String> = [
        "",
        ".",
        "...",
        ". Next sentence",
        ".\n",
        ".\t",
        ".\u{a0}",
        ".\u{1c}",
        ",",
        "。",
        "中",
    ]
    .into_iter()
    .map(str::to_owned)
    .collect();
    suffixes.extend(
        "\"')]}>,;:!?，。；：！？、）］｝】〕》〉」』”’"
            .chars()
            .map(|c| format!(".{c}")),
    );
    for suffix in suffixes {
        let prefix = "备注🙂e\u{301} ";
        let email = "alice@company.co.uk";
        let input = format!("{prefix}{email}{suffix}");
        let report = scanner
            .scan(
                &input,
                &PiiScanOptions {
                    raw_evidence: true,
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.verdict, Verdict::Warn, "{input}");
        assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
        assert_eq!(report.findings.len(), 1, "{input}");
        let finding = &report.findings[0];
        assert_eq!(finding.pii_type, "email");
        assert_eq!(finding.raw_evidence.as_deref(), Some(email));
        assert_eq!(
            (finding.span.start, finding.span.end),
            (prefix.chars().count(), prefix.chars().count() + email.len())
        );
        assert!((finding.confidence - 0.82).abs() < f64::EPSILON);
        assert_eq!(finding.metadata["validator"], "email_syntax");
        assert_eq!(
            report.redacted_text.as_deref(),
            Some(format!("{prefix}a***@company.co.uk{suffix}").as_str())
        );
    }
}

#[test]
fn remote_identity_requires_a_uri_prefix_ending_at_the_address() {
    // The remote-identity URI prefix must end immediately before the address.
    // Python's `$` also matches before one trailing newline, so the V1 oracle
    // classified `scheme://\nuser@host` as a remote identity while a space or
    // a blank line in the same position did not — an anchor artifact that this
    // port's strict `$` never reproduced, silently diverging from V1. The V1
    // anchor is now `\Z`, and this matrix pins the unified adjacency on both
    // engines in both directions.
    let scanner = PiiScanner::new().unwrap();
    for (input, remote) in [
        ("ssh://alice@company.cn.", true),
        ("ssh://\nalice@company.cn.", false),
        ("rsync://\nbob@securecorp.cn.", false),
        ("sftp://\n\nalice@company.cn.", false),
        ("scp:// alice@company.cn.", false),
    ] {
        let report = scanner
            .scan(
                input,
                &PiiScanOptions {
                    include_low_confidence: true,
                    ..Default::default()
                },
            )
            .unwrap();
        let finding = report
            .findings
            .iter()
            .find(|f| f.pii_type == "email")
            .unwrap_or_else(|| panic!("{input}: email finding missing"));
        assert_eq!(
            finding.metadata.get("context").and_then(|v| v.as_str()),
            remote.then_some("remote_identity"),
            "{input}"
        );
        if remote {
            assert!((finding.confidence - 0.35).abs() < f64::EPSILON, "{input}");
        } else {
            assert!(finding.confidence >= 0.82, "{input}");
        }
        // The default threshold keeps the classification difference observable:
        // an adjacent URI hides the address, any separator keeps it reported.
        let default = scanner.scan(input, &PiiScanOptions::default()).unwrap();
        assert_eq!(
            default.findings.iter().any(|f| f.pii_type == "email"),
            !remote,
            "{input}"
        );
    }
}

#[test]
fn email_sentence_rejects_domain_continuations_without_hiding_later_email() {
    let scanner = PiiScanner::new().unwrap();
    let mut suffixes: Vec<String> = [
        ".123", ".c", ".-bad", "._bad", "..evil", ".cn-", "_", "-", ".中", ".🙂", "...123", ".../",
    ]
    .into_iter()
    .map(str::to_owned)
    .collect();
    suffixes.extend("/@+%`([{<\\".chars().map(|c| format!(".{c}")));
    suffixes.push(format!(".{}", "a".repeat(64)));
    for suffix in suffixes {
        let input = format!("alice@company.cn{suffix} bob@securecorp.cn.");
        let report = scanner
            .scan(
                &input,
                &PiiScanOptions {
                    raw_evidence: true,
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.verdict, Verdict::Warn, "{input}");
        assert_eq!(report.findings.len(), 1, "{input}");
        assert_eq!(
            report.findings[0].raw_evidence.as_deref(),
            Some("bob@securecorp.cn"),
            "{input}"
        );
        assert_eq!(
            report.redacted_text.as_deref(),
            Some(format!("alice@company.cn{suffix} b***@securecorp.cn.").as_str())
        );
    }
}

#[test]
fn email_sentence_periods_preserve_existing_validation() {
    let scanner = PiiScanner::new().unwrap();
    let mut invalid = vec![
        ".alice@company.cn".to_owned(),
        "alice.@company.cn".into(),
        "alice..bob@company.cn".into(),
        "alice@-company.cn".into(),
        "alice@company-.cn".into(),
        "alice@company..cn".into(),
        "alice@bad_domain.cn".into(),
        format!("{}@company.cn", "a".repeat(65)),
        format!("alice@{}.cn", "a".repeat(64)),
    ];
    invalid.push(format!(
        "{}@{}.{}.{}.cn",
        "a".repeat(64),
        "b".repeat(63),
        "c".repeat(63),
        "d".repeat(63)
    ));
    for email in invalid {
        let report = scanner
            .scan(&format!("{email}."), &PiiScanOptions::default())
            .unwrap();
        assert!(report.findings.is_empty(), "{email}");
    }
    for (input, context) in [
        ("alice@example.com.", "reserved_domain"),
        ("ssh://alice@company.cn.", "remote_identity"),
    ] {
        assert_eq!(
            scanner
                .scan(input, &PiiScanOptions::default())
                .unwrap()
                .verdict,
            Verdict::Pass
        );
        let report = scanner
            .scan(
                input,
                &PiiScanOptions {
                    include_low_confidence: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.findings.len(), 1);
        assert!((report.findings[0].confidence - 0.35).abs() < f64::EPSILON);
        assert_eq!(report.findings[0].metadata["context"], context);
    }
    for suffix in ["/", "@", "+", "%", "`", "(", "🙂", "\u{301}"] {
        let report = scanner
            .scan(
                &format!("alice@company.cn{suffix}"),
                &PiiScanOptions {
                    raw_evidence: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.findings.len(), 1);
        assert_eq!(
            report.findings[0].raw_evidence.as_deref(),
            Some("alice@company.cn")
        );
    }
}

#[test]
fn all_eleven_types_have_positive_and_negative_examples() {
    let scanner = PiiScanner::new().unwrap();
    for (kind, positive, negative) in [
        ("email", "alice@company.cn", "alice..bob@company.cn"),
        ("phone_cn", "13812345678", "1381234567"),
        ("credit_card", "4111111111111111", "4111111111111112"),
        ("cn_id", "11010519491231002X", "110105194912310021"),
        ("api_key", "sk-abcdefghijklmnopqrstuvwxyz123456", "sk-short"),
        (
            "bearer_token",
            "Bearer abcdefghijklmnopqrstuvwxyz",
            "Bearer short",
        ),
        (
            "aliyun_access_key_id",
            "ALIBABA_CLOUD_ACCESS_KEY_ID=AbCdEfGhIjKlMnOp",
            "LTAIAbCdEfGhIjKlMnOp",
        ),
        (
            "aliyun_access_key_secret",
            "ALIBABA_CLOUD_ACCESS_KEY_SECRET=AbCdEfGhIjKlMnOp",
            "access_key_secret=AbCdEfGhIjKlMnOp",
        ),
        (
            "generic_secret_field",
            "password=abcdefghijklmnop",
            "password=short",
        ),
        ("jwt", EMPTY_CLAIMS_JWT, "abcdefgh.ijklmnop.qrstuvwx"),
        (
            "private_key",
            "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PRIVATE KEY-----",
            "-----BEGIN PRIVATE KEY-----\nfixture\n-----END PUBLIC KEY-----",
        ),
    ] {
        for (input, expected) in [(positive, true), (negative, false)] {
            let report = scanner.scan(input, &PiiScanOptions::default()).unwrap();
            assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
            assert_eq!(
                report.findings.iter().any(|f| f.pii_type == kind),
                expected,
                "{kind}: {input}"
            );
        }
    }
}

#[test]
fn zero_placeholders_are_not_cards_and_unicode_ids_keep_validation() {
    let scanner = PiiScanner::new().unwrap();
    for input in [
        "0000000000000000",
        "００００００００００００００００",
        "0000 0000 0000 0000",
    ] {
        let report = scanner.scan(input, &PiiScanOptions::default()).unwrap();
        assert!(!report.findings.iter().any(|f| f.pii_type == "credit_card"));
    }
    for (input, expected) in [
        ("1101051949１２31002X", true),
        ("１１０１０５１９４９１２３１００２Ｘ", true),
        ("１１０１０５１９４９１２３１００２ｘ", true),
        ("１１０１０５１９４９１２３１００１１", true),
        ("１１０１０５１９４９０２３１００２Ｘ", false),
        ("１１０１０５１９４９１２３１００２１", false),
    ] {
        let report = scanner
            .scan(
                input,
                &PiiScanOptions {
                    raw_evidence: true,
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        let id = report.findings.iter().find(|f| f.pii_type == "cn_id");
        assert_eq!(id.is_some(), expected, "{input}");
        if let Some(id) = id {
            assert_eq!(id.raw_evidence.as_deref(), Some(input));
            assert_eq!((id.span.start, id.span.end), (0, 18));
            assert_ne!(report.redacted_text.as_deref(), Some(input));
        }
    }
}

#[test]
fn jwt_json_shape_does_not_inherit_python_integer_or_recursion_limits() {
    let scanner = PiiScanner::new().unwrap();
    let nested = format!("{}0{}", "[".repeat(1100), "]".repeat(1100));
    let payloads = [
        "{}".to_owned(),
        " { }  ".to_owned(),
        format!("{{\"n\":{}}}", "7".repeat(5000)),
        format!("{{\"nested\":{nested}}}"),
    ];
    for payload in payloads {
        let token = format!(
            "{}.{}.{}",
            URL_SAFE_NO_PAD.encode(r#"{"alg":"HS256"}"#),
            URL_SAFE_NO_PAD.encode(&payload),
            URL_SAFE_NO_PAD.encode([0_u8; 32])
        );
        let report = scanner
            .scan(
                &token,
                &PiiScanOptions {
                    raw_evidence: true,
                    ..Default::default()
                },
            )
            .unwrap();
        let jwt = report
            .findings
            .iter()
            .find(|f| f.pii_type == "jwt")
            .unwrap();
        assert_eq!(jwt.raw_evidence.as_deref(), Some(token.as_str()));
        assert_eq!((jwt.span.start, jwt.span.end), (0, token.len()));
        assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    }
    for payload in [r#"{"n":01}"#, r#"{"n":1e}"#, r#"{"nested":[0}"#, "[]"] {
        let token = format!(
            "{}.{}.{}",
            URL_SAFE_NO_PAD.encode(r#"{"alg":"HS256"}"#),
            URL_SAFE_NO_PAD.encode(payload),
            URL_SAFE_NO_PAD.encode([0_u8; 32])
        );
        let report = scanner.scan(&token, &PiiScanOptions::default()).unwrap();
        assert!(
            !report.findings.iter().any(|f| f.pii_type == "jwt"),
            "{payload}"
        );
    }
}

#[test]
fn canonical_ci_cd_and_cloud_token_prefixes_are_detected() {
    let scanner = PiiScanner::new().unwrap();
    for (positive, negative) in [
        (
            // GitHub fine-grained personal access token (github_pat_ + 22+ chars).
            "github_pat_11ABCDEFG0abcdefghijabcdefghij1234567890ABCDEFGHIJKL",
            "github_pat_short",
        ),
        ("glpat-abcdefghijklmnopqrst", "glpat-short"),
        ("pypi-AgEIcHlwcm90ZWN0aW9uX3Rva2VuX2hlcmU", "pypi-index"),
        ("npm_abcdefghijklmnopqrstuvwxyz", "npm_short"),
        // The canonical AWS documentation example key; published, not live.
        ("AKIAIOSFODNN7EXAMPLE", "AKIAshort"),
    ] {
        for (input, expected) in [(positive, true), (negative, false)] {
            let report = scanner.scan(input, &PiiScanOptions::default()).unwrap();
            assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
            assert_eq!(
                report.findings.iter().any(|f| f.pii_type == "api_key"),
                expected,
                "api_key: {input}"
            );
        }
    }
}

#[test]
fn token_prefixes_respect_word_boundaries_and_minima() {
    let scanner = PiiScanner::new().unwrap();
    // A word character directly before the prefix disqualifies the match (the
    // api_key matcher's own lookbehind), and prefixes below the length floor
    // never become findings even inside longer words.
    for embedded in [
        "wordglpat-abcdefghijklmnopqrstuvwxyz",
        "xnpm_abcdefghijklmnopqrstuvwxyz",
        "myAKIAIOSFODNN7EXAMPLE",
        "glpat-abc",
    ] {
        let report = scanner.scan(embedded, &PiiScanOptions::default()).unwrap();
        assert!(
            !report.findings.iter().any(|f| f.pii_type == "api_key"),
            "api_key: {embedded}"
        );
    }
}

#[test]
fn compound_secret_field_names_are_detected() {
    let scanner = PiiScanner::new().unwrap();
    // Qualified names carrying the same secret semantics as the bare names:
    // environment-style SNAKE_CASE and the qualifier-first two-word forms.
    for input in [
        "DB_PASSWORD=sup3rs3cretPw9",
        "MYSQL_ROOT_PASSWORD=anotherLongSecret1",
        "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI7TESTKEY2",
        "GITHUB_TOKEN=compoundSessionValue9",
        "SESSION_TOKEN=compoundSessionValue9",
        "SECRET_KEY=django-insecure-example-key",
        "PRIVATE_KEY=unencryptedkeymaterial1",
        "AUTH_TOKEN=neutralAlphanumeric12",
        "access_token=ya29.examplevalues123",
        "redis_password=replica-auth-secret9",
    ] {
        let report = scanner.scan(input, &PiiScanOptions::default()).unwrap();
        assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
        assert!(
            report
                .findings
                .iter()
                .any(|f| f.pii_type == "generic_secret_field"),
            "generic_secret_field: {input}"
        );
    }
}

#[test]
fn github_pat_candidates_past_the_bounded_tail_keep_full_spans() {
    // The candidate tail is capped so rejected prefixes rescan a bounded
    // span; accepted candidates still extend to the token's word boundary,
    // so fine-grained PATs longer than the cap keep full-span findings.
    let token = format!("github_pat_{}", "C".repeat(90));
    let report = PiiScanner::new()
        .unwrap()
        .scan(&token, &PiiScanOptions::default())
        .unwrap();
    assert_eq!(report.findings.len(), 1);
    assert_eq!(report.findings[0].pii_type, "api_key");
    assert_eq!(report.findings[0].span.start, 0);
    assert_eq!(report.findings[0].span.end, token.chars().count());
}

#[test]
fn compound_field_matching_stays_anchored_to_secret_tails() {
    let scanner = PiiScanner::new().unwrap();
    // A secret word in the middle of a compound name, or a non-secret tail,
    // must not produce a finding; the separator still has to be followed by
    // the value, so mid-compound tails are rejected by the existing shape.
    for input in [
        "MAX_TOKEN_LIFETIME=3600",
        "TOKEN_LIFETIME=3600",
        "PASSWORD_MIN_LENGTH=12",
        "API_KEY_ID=AKIAIOSFODNN7EXAMPLE",
        "FOREIGN_KEY=customers_order_id",
        "mypassword=hunter2secret9",
    ] {
        let report = scanner.scan(input, &PiiScanOptions::default()).unwrap();
        assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
        assert!(
            !report
                .findings
                .iter()
                .any(|f| f.pii_type == "generic_secret_field"),
            "generic_secret_field: {input}"
        );
    }
}

#[test]
fn compound_field_labels_never_re_expose_the_matched_name() {
    let scanner = PiiScanner::new().unwrap();
    // The compound alternative spans the whole input-derived name; the API
    // key embedded in it is masked in evidence, so metadata.field was the one
    // place a raw credential could survive in the normal client report.
    let report = scanner
        .scan(
            "sk_live_abcdefghijklmnop_PASSWORD=abcdefghijklmno9",
            &PiiScanOptions::default(),
        )
        .unwrap();
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    let field = report
        .findings
        .iter()
        .find(|f| f.pii_type == "generic_secret_field")
        .expect("compound detection must survive the label fix")
        .metadata
        .get("field")
        .and_then(serde_json::Value::as_str)
        .unwrap()
        .to_owned();
    assert_eq!(field, "..._PASSWORD");
    let serialized = serde_json::to_string(&report).unwrap();
    assert!(
        !serialized.contains("sk_live_abcdefghijklmnop"),
        "the raw credential must not survive in the serialized report"
    );
}

#[test]
fn compound_field_metadata_stays_within_the_report_budget() {
    let scanner = PiiScanner::new().unwrap();
    // A megabyte qualifier run in front of a secret tail used to be captured
    // whole into metadata.field, breaking the 512 KiB report contract that
    // report::bound_report debug-asserts (report::REPORT_BYTES).
    let input = format!("{}_TOKEN=abcdefghijklmno9", "A".repeat(1_100_000));
    let report = scanner.scan(&input, &PiiScanOptions::default()).unwrap();
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    assert_eq!(
        report.summary.by_type.get("generic_secret_field"),
        Some(&1),
        "detection must survive the metadata bound"
    );
    assert!(!report.summary.findings_truncated);
    let field = report
        .findings
        .iter()
        .find(|f| f.pii_type == "generic_secret_field")
        .unwrap()
        .metadata
        .get("field")
        .and_then(serde_json::Value::as_str)
        .unwrap()
        .to_owned();
    assert_eq!(field, "..._TOKEN");
    let serialized = serde_json::to_vec_pretty(&report).unwrap();
    assert!(
        serialized.len() <= 512 * 1024,
        "serialized report is {} bytes",
        serialized.len()
    );
}

#[test]
fn compound_prefix_scanning_is_bounded_on_segmented_hyphen_runs() {
    // The compound prefix is capped at eight separator-delimited segments
    // ((?:[-_][A-Za-z0-9]+){0,8}[-_]); before that bound, a segmented
    // hyphen/underscore run ahead of a secret keyword drove quadratic
    // rescanning. A run far past the bound must stay inside the scan budget
    // (the pre-bound pattern needed ~17 s on this input) and detection must
    // still anchor at the secret tail.
    let scanner = PiiScanner::new().unwrap();
    let segmented = "seg-".repeat(50_000);
    let input = format!("{segmented}tail_TOKEN=abcdefghijklmno9");
    let report = scanner.scan(&input, &PiiScanOptions::default()).unwrap();
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    assert!(
        report
            .findings
            .iter()
            .any(|f| f.pii_type == "generic_secret_field"),
        "detection must anchor at the secret tail past the segment bound"
    );

    // Negative prefix: the same run with no secret tail must find nothing
    // and still complete inside the same budget.
    let negative = format!("{segmented}tail_LIFETIME=abcdefghijklmno9");
    let report = scanner.scan(&negative, &PiiScanOptions::default()).unwrap();
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    assert!(
        !report
            .findings
            .iter()
            .any(|f| f.pii_type == "generic_secret_field"),
        "no secret tail means no compound finding"
    );

    // Within the bound the full compound name is still captured.
    let bounded = "db-primary-replica-cache_pool_TOKEN=abcdefghijklmno9";
    let report = scanner.scan(bounded, &PiiScanOptions::default()).unwrap();
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    assert!(
        report
            .findings
            .iter()
            .any(|f| f.pii_type == "generic_secret_field"),
        "segmented names inside the bound stay detected"
    );
}

#[test]
fn cookie_fields_are_classified_and_redacted() {
    let scanner = PiiScanner::new().unwrap();
    for input in [
        "Cookie: session=synthetic-session-value-123456",
        "cookie=synthetic-session-value-123456",
        "set_cookie: synthetic-session-value-123456",
    ] {
        let report = scanner
            .scan(
                input,
                &PiiScanOptions {
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.verdict, Verdict::Deny, "{input}");
        assert!(
            report
                .findings
                .iter()
                .any(|f| f.pii_type == "generic_secret_field"),
            "{input}"
        );
        let redacted = report.redacted_text.unwrap();
        assert!(
            !redacted.contains("synthetic-session-value-123456"),
            "{input}"
        );
    }
}

#[test]
fn set_cookie_redaction_preserves_non_secret_attributes() {
    let scanner = PiiScanner::new().unwrap();
    let input =
        "Set-Cookie: session=synthetic-session-value-123456; Path=/; HttpOnly; SameSite=Lax";
    let report = scanner
        .scan(
            input,
            &PiiScanOptions {
                redact_output: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(report.verdict, Verdict::Deny);
    assert!(
        report
            .findings
            .iter()
            .any(|f| f.pii_type == "generic_secret_field")
    );
    let redacted = report.redacted_text.unwrap();
    assert!(!redacted.contains("synthetic-session-value-123456"));
    assert!(redacted.contains("Path=/"), "{redacted}");
    assert!(redacted.contains("HttpOnly"), "{redacted}");
    assert!(redacted.contains("SameSite=Lax"), "{redacted}");
}

#[test]
fn ordinary_and_empty_cookie_fields_are_not_flagged() {
    let scanner = PiiScanner::new().unwrap();
    for input in [
        "theme=dark-mode-preference-value",
        "feature_cookie=synthetic-session-value-123456",
        "feature-cookie: synthetic-session-value-123456",
        "feature-set-cookie: synthetic-session-value-123456",
        "SESSION_COOKIE=synthetic-session-value-123456",
        "Cookie:",
        "Cookie: ",
        "set_cookie=",
        "Set-Cookie: Path=/; HttpOnly",
    ] {
        let report = scanner
            .scan(
                input,
                &PiiScanOptions {
                    redact_output: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert!(
            !report
                .findings
                .iter()
                .any(|f| f.pii_type == "generic_secret_field"),
            "{input}"
        );
    }
}

#[test]
fn url_userinfo_credentials_are_classified_and_redacted() {
    let scanner = PiiScanner::new().unwrap();
    for (input, password, expected_redacted) in [
        (
            "https://admin:s3cr3tpassw0rd@db.internal.example/prod",
            "s3cr3tpassw0rd",
            "https://admin:s3cr...[REDACTED]...w0rd@db.internal.example/prod",
        ),
        (
            "https://admin:s3cr3tpassw0rd@db.company.cn:5432/prod?ssl=true",
            "s3cr3tpassw0rd",
            "https://admin:s3cr...[REDACTED]...w0rd@db.company.cn:5432/prod?ssl=true",
        ),
        (
            "http://user:shortpw@10.0.0.1:8080/app",
            "shortpw",
            "http://user:[REDACTED]@10.0.0.1:8080/app",
        ),
        (
            "HTTPS://deploy:SuperSecret99@registry.example.com/v2/",
            "SuperSecret99",
            "HTTPS://deploy:Supe...[REDACTED]...et99@registry.example.com/v2/",
        ),
        (
            "https://svc:part1:part2:part3@api.internal:8443/v1",
            "part1:part2:part3",
            "https://svc:part...[REDACTED]...art3@api.internal:8443/v1",
        ),
        (
            "https://admin:p%40ss%3Aw0rd123@db.example.org/status",
            "p%40ss%3Aw0rd123",
            "https://admin:p%40...[REDACTED]...d123@db.example.org/status",
        ),
        (
            "https://admin:s3cr3tpassw0rd@[2001:db8::1]:8443/prod",
            "s3cr3tpassw0rd",
            "https://admin:s3cr...[REDACTED]...w0rd@[2001:db8::1]:8443/prod",
        ),
        (
            "访问 \"https://admin:s3cr3tpassw0rd@db.company.cn/prod\" 失败",
            "s3cr3tpassw0rd",
            "访问 \"https://admin:s3cr...[REDACTED]...w0rd@db.company.cn/prod\" 失败",
        ),
        (
            "http://foo:https://admin:s3cr3tpassw0rd@db.company.cn/prod",
            "s3cr3tpassw0rd",
            "http://foo:https://admin:s3cr...[REDACTED]...w0rd@db.company.cn/prod",
        ),
    ] {
        let report = scanner
            .scan(
                input,
                &PiiScanOptions {
                    redact_output: true,
                    raw_evidence: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert_eq!(report.verdict, Verdict::Deny, "{input}");
        assert_eq!(report.findings.len(), 1, "{input}: {:?}", report.findings);
        let finding = &report.findings[0];
        assert_eq!(finding.pii_type, "api_key", "{input}");
        assert_eq!(finding.category, "credential", "{input}");
        assert_eq!(finding.raw_evidence.as_deref(), Some(password), "{input}");
        assert_eq!(finding.metadata["pattern"], "url_userinfo", "{input}");
        let char_start = input[..input.find(password).unwrap()].chars().count();
        assert_eq!(
            (finding.span.start, finding.span.end),
            (char_start, char_start + password.chars().count()),
            "{input}"
        );
        assert_eq!(
            report.redacted_text.as_deref(),
            Some(expected_redacted),
            "{input}"
        );
    }
}

#[test]
fn url_userinfo_preserves_email_username_and_suppresses_password_host_email() {
    let scanner = PiiScanner::new().unwrap();
    let input = "https://alice@company.cn:s3cr3tpassw0rd@db.company.cn/prod";
    let report = scanner
        .scan(
            input,
            &PiiScanOptions {
                redact_output: true,
                raw_evidence: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(report.verdict, Verdict::Deny);
    let pairs: Vec<_> = report
        .findings
        .iter()
        .map(|f| (f.pii_type.as_str(), f.raw_evidence.as_deref().unwrap()))
        .collect();
    assert_eq!(pairs, [("api_key", "s3cr3tpassw0rd")]);
    assert_eq!(
        report.redacted_text.as_deref(),
        Some("https://alice@company.cn:s3cr...[REDACTED]...w0rd@db.company.cn/prod")
    );

    let low_conf = scanner
        .scan(
            input,
            &PiiScanOptions {
                include_low_confidence: true,
                redact_output: true,
                raw_evidence: true,
                ..Default::default()
            },
        )
        .unwrap();
    let low_pairs: Vec<_> = low_conf
        .findings
        .iter()
        .map(|f| (f.pii_type.as_str(), f.raw_evidence.as_deref().unwrap()))
        .collect();
    assert_eq!(
        low_pairs,
        [("email", "alice@company.cn"), ("api_key", "s3cr3tpassw0rd")]
    );
}

#[test]
fn ordinary_urls_and_malformed_userinfo_are_not_flagged_as_api_keys() {
    let scanner = PiiScanner::new().unwrap();
    for input in [
        "https://db.internal.example:8443/prod",
        "https://admin@db.internal.example/prod",
        "https://admin@db.internal.example:8443/prod",
        "https://example.com:8080/packages/@scope/pkg",
        "https://example.com:8080?reply=alice@company.cn",
        "https://example.com:8080#user@section",
        "https://example.com:8080,alice@company.cn",
        "https://:password@example.com/prod",
        "https://admin:@example.com/prod",
        "https://admin:password@/prod",
        "https://admin:password@",
        "https://admin:password@:8080/prod",
        "https://admin:password@[]:8080/prod",
        "https://admin:password@[2001:db8::1/prod",
        "https://admin[1]:password@example.com/prod",
        "mailto:user:pass@company.cn",
        "ssh://deploy@securecorp.cn/home/deploy",
        "nothttps://admin:s3cr3tpassw0rd@db.internal.example/prod",
        "my_http://admin:s3cr3tpassw0rd@db.internal.example/prod",
        "foo-https://admin:s3cr3tpassw0rd@db.internal.example/prod",
    ] {
        let report = scanner
            .scan(
                input,
                &PiiScanOptions {
                    include_low_confidence: true,
                    ..Default::default()
                },
            )
            .unwrap();
        assert!(
            !report.findings.iter().any(|f| f.pii_type == "api_key"),
            "{input}: {:?}",
            report.findings
        );
    }
}

#[test]
fn long_unterminated_url_authority_stays_linear_and_reaches_trailing_credential() {
    let scanner = PiiScanner::new().unwrap();
    let input = format!(
        "https://user:{} https://admin:s3cr3tpassw0rd@db.company.cn/prod",
        "a".repeat(256_000)
    );
    let report = scanner
        .scan(
            &input,
            &PiiScanOptions {
                raw_evidence: true,
                ..Default::default()
            },
        )
        .unwrap();
    assert_eq!(report.summary.coverage.status, CoverageStatus::Complete);
    assert_eq!(report.findings.len(), 1);
    assert_eq!(report.findings[0].pii_type, "api_key");
    assert_eq!(
        report.findings[0].raw_evidence.as_deref(),
        Some("s3cr3tpassw0rd")
    );
}
