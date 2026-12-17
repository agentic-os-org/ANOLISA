use asc_policy_cedar::{CedarError, file_protection, pst, validate};
use asc_policy_types::cedar::{CedarPolicySource, CedarSchemaReference};
use asc_policy_types::identifiers::{ResourceId, Revision};
use cedar_policy::PolicySet;

fn source(text: &str) -> CedarPolicySource {
    CedarPolicySource {
        schema: CedarSchemaReference {
            schema_id: ResourceId::new("seccore.system").unwrap(),
            revision: Revision::new(3).unwrap(),
        },
        text: text.into(),
    }
}

#[test]
fn runtime_subject_and_advice_round_trip_in_schema_one() {
    let text = r#"
@advice("{\"verdict\":\"escalate\",\"reason\":\"approval_required\"}")
permit(principal == SecCore::Subject::"worker", action == SecCore::Action::"process.spawn", resource)
when { principal has agentType && principal.agentType == "codex" && resource.program == "gh" };
"#;
    validate(&source(text)).unwrap();
    let policies = PolicySet::from_pst(pst(&source(text)).unwrap()).unwrap();
    assert!(
        policies
            .policies()
            .next()
            .unwrap()
            .annotation("advice")
            .unwrap()
            .contains("approval_required")
    );
}

#[test]
fn forbid_message_round_trips_at_the_utf8_byte_limit_without_changing_file_protection() {
    let rule = r#"@id("private") forbid(principal, action == SecCore::Action::"file.read", resource)
        when { resource.path == "/private" };"#;
    let message = "\u{e9}".repeat(256);
    let annotated = source(&format!(r#"@message("{message}") {rule}"#));
    let policies = PolicySet::from_pst(pst(&annotated).unwrap()).unwrap();
    let policy = policies.policies().next().unwrap();
    assert_eq!(policy.annotation("message"), Some(message.as_str()));

    let plan = |input| {
        file_protection::translate(input, |rule| rule.target(rule.range.as_ref().unwrap())).unwrap()
    };
    assert_eq!(plan(&annotated), plan(&source(rule)));
}

#[test]
fn messages_reject_permits_blank_multiline_control_and_oversize_values() {
    let oversized = format!("{}x", "\u{e9}".repeat(256));
    for (effect, value) in [
        ("permit", "denied"),
        ("forbid", ""),
        ("forbid", "   "),
        ("forbid", "\u{200b}"),
        ("forbid", " \u{200c}\u{200d}\u{2060}\u{feff}\u{3000}"),
        ("forbid", "\u{0301}\u{fe0f}"),
        ("forbid", r"first\nsecond"),
        ("forbid", r"tab\there"),
        ("forbid", "first\u{2028}second"),
        ("forbid", "first\u{2029}second"),
        ("forbid", "first\u{061c}second"),
        ("forbid", "first\u{200f}second"),
        ("forbid", "first\u{202e}second"),
        ("forbid", "first\u{2066}second"),
        ("forbid", oversized.as_str()),
    ] {
        let text = format!(r#"@message("{value}") {effect}(principal, action, resource);"#);
        assert!(
            matches!(
                validate(&source(&text)),
                Err(CedarError::Unsupported { .. })
            ),
            "{text:?}"
        );
    }
}

#[test]
fn visible_messages_preserve_joiners_and_word_boundaries() {
    for message in [
        "local\u{200b}only",
        "\u{1f469}\u{200d}\u{1f4bb}",
        "e\u{301}",
    ] {
        let text = format!(r#"@message("{message}") forbid(principal, action, resource);"#);
        let policies = PolicySet::from_pst(pst(&source(&text)).unwrap()).unwrap();
        assert_eq!(
            policies.policies().next().unwrap().annotation("message"),
            Some(message)
        );
    }
}

#[test]
fn runtime_advice_rejects_unknown_or_unfulfillable_shapes() {
    for annotation in [
        r#"@advice("require_confirmation")"#,
        r#"@advice("{\"verdict\":\"allow\"}")"#,
        r#"@advice("{\"verdict\":\"transform\"}")"#,
        r#"@advice("{\"verdict\":\"warn\",\"typo\":true}")"#,
        r#"@unknown("value")"#,
    ] {
        let text = format!("{annotation} permit(principal, action, resource);");
        assert!(
            matches!(
                validate(&source(&text)),
                Err(CedarError::Unsupported { .. })
            ),
            "{text}"
        );
    }
    assert!(
        validate(&source(
            r#"@advice("{\"verdict\":\"escalate\"}") forbid(principal,action,resource);"#,
        ))
        .is_err()
    );
}

#[test]
fn concurrent_schema_users_share_one_revision_and_reject_foreign_references() {
    use asc_policy_cedar::schema::{embedded_reference, shared_schema};
    use std::sync::Barrier;

    let start = Barrier::new(4);
    std::thread::scope(|scope| {
        let workers: Vec<_> = (0..4)
            .map(|_| {
                scope.spawn(|| {
                    start.wait();
                    shared_schema(&embedded_reference()).unwrap()
                })
            })
            .collect();
        for worker in workers {
            let shared = worker.join().unwrap();
            assert!(std::ptr::eq(
                shared,
                shared_schema(&embedded_reference()).unwrap()
            ));
        }
    });
    let mut unknown = embedded_reference();
    unknown.schema_id = ResourceId::new("another.system").unwrap();
    let mut stale = embedded_reference();
    stale.revision = Revision::new(1).unwrap();
    for invalid in [unknown, stale] {
        assert!(matches!(
            shared_schema(&invalid),
            Err(CedarError::UnsupportedSchema { .. })
        ));
    }
}
