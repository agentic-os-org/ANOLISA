//! Cross-check confirmed input against independently evaluated decisions.
use asc_intent::requirements::{Action, Effect, Requirements, Rule, VERSION};
use asc_intent::verify::{check_symbolic, verify};

fn example() -> Requirements {
    Requirements {
        format_version: VERSION.into(),
        agent_type: Some("cosh".into()),
        rules: vec![
            Rule {
                action: Action::Read,
                effect: Effect::Allow,
                path: Some("/logs/**".into()),
                line: None,
            },
            Rule {
                action: Action::Write,
                effect: Effect::Confirm,
                path: Some("/out/report".into()),
                line: None,
            },
            Rule {
                action: Action::Delete,
                effect: Effect::Deny,
                path: Some("/logs/old".into()),
                line: None,
            },
            Rule {
                action: Action::Network,
                effect: Effect::Deny,
                path: None,
                line: None,
            },
        ],
    }
}

#[test]
fn clarification_uses_scope_coverage_and_keeps_unrelated_choices_independent() {
    let mut spec = example();
    assert_eq!(spec.unprotected_inputs(), [0]);
    assert!(!spec.needs_network_choice());
    spec.rules.pop();
    assert!(spec.needs_network_choice());
    let mut sub = spec.rules[0].clone();
    sub.path = Some("/logs/old".into());
    spec.rules.insert(0, sub);
    assert_eq!(spec.unprotected_inputs(), [1]);
    spec.rules[3].path = Some("/logs/**".into());
    assert!(spec.unprotected_inputs().is_empty());
    assert!(spec.needs_network_choice());
    spec.rules[3].path = Some("/logs2/**".into());
    assert_eq!(spec.unprotected_inputs(), [1]);
    spec.rules[2].effect = Effect::Deny;
    assert!(!spec.needs_network_choice());
    assert!(spec.unprotected_inputs().is_empty());
}

#[test]
fn independently_check_paths_operations_and_guards() {
    let r = example();
    let preview = r.compile().unwrap();
    assert_eq!(
        preview.statements,
        vec![vec![1], vec![2, 3], vec![4], vec![5]]
    );
    let text = &preview.artifact.text;
    let report = verify(&r, text, None).unwrap();
    assert!(report.checked > 10);
    assert!(report.violations.is_empty(), "{report:?}");
    for other in [
        text.replace("/logs", "/log"),
        text.replace("/out/report", "/out"),
        text.replace("cosh", "other"),
        text.replace("delete", "write"),
    ] {
        assert!(!verify(&r, &other, None).unwrap().violations.is_empty());
    }
}

#[tokio::test]
async fn solver_replays_the_witness_when_installed() {
    if std::env::var_os("CVC5").is_none() {
        return;
    }
    let r = example();
    let text = r.compile().unwrap().artifact.text;
    assert_eq!(check_symbolic(&r, &text).await.unwrap(), None);
    assert!(
        check_symbolic(&r, &text.replace("/logs", "/other"))
            .await
            .unwrap()
            .is_some()
    );
}

#[test]
fn reject_conflicts_missing_fields_and_invented_sources() {
    use asc_intent::requirements::{RequirementError, Suggestions};
    let mut r = example();
    let mut deny = r.rules[0].clone();
    deny.path = Some("/**".into());
    deny.effect = Effect::Deny;
    r.rules.push(deny);
    assert!(matches!(
        r.validate(),
        Err(RequirementError::Conflict(1, 5))
    ));
    r.rules.truncate(1);
    r.rules[0].path = None;
    assert!(matches!(r.validate(), Err(RequirementError::Target(1))));
    r.rules[0].action = Action::Network;
    r.rules[0].effect = Effect::Confirm;
    let text = r.compile().unwrap().artifact.text;
    assert!(verify(&r, &text, None).unwrap().violations.is_empty());
    r.rules[0].effect = Effect::Allow;
    assert_eq!(
        verify(&r, &text, None).unwrap().violations[0].actual,
        "confirm"
    );
    r.rules[0].path = Some("/a".into());
    assert!(r.validate().is_err());
    r.rules[0].action = Action::Modify;
    r.rules[0].effect = Effect::Confirm;
    assert!(matches!(r.validate(), Err(RequirementError::Approval(1))));
    r.rules[0].effect = Effect::Deny;
    let mut draft = Suggestions {
        rules: r.rules,
        unresolved: vec![],
    };
    assert!(draft.check("protect /a").is_err());
    draft.rules[0].line = Some(1);
    assert!(draft.check("protect /a").is_ok());
    assert!(draft.check("protect /ab").is_err());
    assert!(draft.check("protect /x/a").is_err());
    assert!(draft.check("protect /a/b").is_err());
    assert!(draft.check("protect /b").is_err());
    draft.rules.clear();
    assert!(draft.check("protect /b").is_err());
}

#[test]
fn deny_exceptions_are_enforced_even_when_default_deny_masks_an_omission() {
    let mut spec = example();
    spec.agent_type = None;
    spec.rules = vec![
        Rule {
            action: Action::Write,
            effect: Effect::Allow,
            path: Some("/work/**".into()),
            line: None,
        },
        Rule {
            action: Action::Modify,
            effect: Effect::Deny,
            path: Some("/work/old".into()),
            line: None,
        },
        Rule {
            action: Action::Exec,
            effect: Effect::Allow,
            path: Some("/bin/tool".into()),
            line: None,
        },
    ];
    let text = spec.compile().unwrap().artifact.text;
    assert!(verify(&spec, &text, None).unwrap().violations.is_empty());
    let wide = text.replace("/work", "/workspace");
    assert!(!verify(&spec, &wide, None).unwrap().violations.is_empty());
    spec.rules.remove(0);
    let mut incomplete = spec.clone();
    incomplete.rules.remove(0);
    let report = verify(&spec, &incomplete.compile().unwrap().artifact.text, None).unwrap();
    assert_eq!(report.violations[0].expected, "forbid");
    assert_eq!(report.violations[0].actual, "ungranted");
    assert!(verify(&spec, "bad syntax", None).is_err());
    let conditional = r#"permit(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource is SecCore::File) when { context.input.program == "/bin/tool" };"#;
    assert!(matches!(
        verify(&spec, conditional, None),
        Err(asc_intent::verify::VerificationError::Unknown(_))
    ));
}

#[test]
fn confirmations_need_both_the_gate_and_file_access() {
    let mut r = example();
    r.rules = vec![r.rules[1].clone()];
    let text = r.compile().unwrap().artifact.text;
    for (remove, actual) in [(0, "confirmation_without_grant"), (1, "allow")] {
        let changed = text
            .parse::<cedar_policy::PolicySet>()
            .unwrap()
            .policies()
            .nth(1 - remove)
            .unwrap()
            .to_string();
        assert_eq!(
            verify(&r, &changed, None).unwrap().violations[0].actual,
            actual
        );
    }
    let mut grant = r.rules[0].clone();
    grant.effect = Effect::Allow;
    r.rules[0].path = Some("/out/**".into());
    r.rules.push(grant);
    assert!(r.validate().is_err());
}

#[test]
fn identity_dependent_headers_do_not_pass_for_a_fixed_probe() {
    let mut r = example();
    r.agent_type = None;
    r.rules.truncate(1);
    r.rules[0].path = Some("/one".into());
    let text = r.compile().unwrap().artifact.text;
    for policy in [
        text.replace(
            "principal is SecCore::Subject",
            r#"principal is SecCore::Subject in SecCore::Subject::"request""#,
        ),
        text.replace(
            "resource is SecCore::File",
            r#"resource is SecCore::File in SecCore::File::"/one""#,
        ),
    ] {
        assert!(matches!(
            verify(&r, &policy, None),
            Err(asc_intent::verify::VerificationError::Unknown(_))
        ));
    }
}
