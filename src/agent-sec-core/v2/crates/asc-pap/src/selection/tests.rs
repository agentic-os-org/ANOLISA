use super::*;
use asc_foundation_types::Revision;
use asc_policy_cedar::schema::embedded_reference;
use asc_policy_cedar::selection::SelectedStatement;

const READ: &str = r#"forbid(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource is SecCore::File) when { resource.path == "/private" };"#;

fn policy(id: &str, revision: u32, text: &str) -> PreparedPolicy {
    PreparedPolicy {
        policy_id: ResourceId::new(id).unwrap(),
        policy_name: id.into(),
        revision: Revision::new(revision).unwrap(),
        template: PolicySource::Cedar(CedarPolicySource {
            schema: embedded_reference(),
            text: text.into(),
        }),
        deployment: None,
        credential_bindings: Vec::new(),
    }
}

fn snapshot(generation: u64, policies: Vec<PreparedPolicy>) -> PolicySnapshot {
    PolicySnapshot {
        generation,
        policies,
    }
}

fn select(input: &ValidatedStatement<'_>) -> Selection {
    input.selection(SelectedStatement::Whole)
}

#[test]
fn only_identical_admitted_snapshots_share_storage() {
    let one = policy("alpha", 1, READ);
    let first = snapshot(4, vec![one.clone(), policy("beta", 1, READ)]);
    let original = Sources::load(first.clone(), None).unwrap();
    let same = Sources::load(first, Some(&original)).unwrap();
    assert!(Arc::ptr_eq(&same, &original));
    let subset = Sources::load(snapshot(4, vec![one.clone()]), Some(&original)).unwrap();
    assert_eq!(subset.policies.len(), 1);
    assert!(!Arc::ptr_eq(&subset, &original));
    let next = Sources::load(snapshot(5, vec![one]), Some(&subset)).unwrap();
    assert_eq!(next.generation, 5);
    assert!(!Arc::ptr_eq(&next, &subset));
    assert!(Arc::ptr_eq(
        subset.parsed[0].as_ref().unwrap(),
        next.parsed[0].as_ref().unwrap()
    ));
}

#[test]
fn shared_rules_keep_each_sources_identity_revision_and_digest() {
    let beta = policy("beta", 2, READ);
    let previous = Sources::load(snapshot(1, vec![beta.clone()]), None).unwrap();
    let policies = vec![policy("alpha", 1, READ), beta];
    let sources = Sources::load(snapshot(2, policies.clone()), Some(&previous)).unwrap();
    let view = ConsumerPolicySet::build(sources, select, true).unwrap();
    let rows: Vec<_> = view.iter().collect();
    assert_eq!(rows.len(), 2);
    assert!(std::ptr::eq(rows[0].0.rule, rows[1].0.rule));
    let mut expected = Vec::new();
    for ((input, selection), policy) in rows.iter().zip(policies) {
        assert_eq!(selection.source.policy_id, policy.policy_id);
        assert_eq!(selection.source.revision, policy.revision);
        assert_eq!(selection.source.statement_id, input.rule.id);
        let PolicySource::Cedar(source) = policy.template else {
            unreachable!()
        };
        expected.push(AuthorizationPolicy {
            policy_id: policy.policy_id,
            revision: policy.revision,
            source,
        });
    }
    assert_eq!(
        view.authorization_version().unwrap(),
        authorization_digest(&expected).unwrap()
    );
}

#[test]
fn exact_text_annotations_and_local_ids_are_part_of_the_key() {
    let alternate = READ.replace("/private", "/other");
    let sources = Sources::load(
        snapshot(
            1,
            vec![
                policy("alpha", 1, READ),
                policy("beta", 1, &format!("{alternate}\n{READ}")),
                policy("gamma", 1, &format!(r#"@id("different") {READ}"#)),
            ],
        ),
        None,
    )
    .unwrap();
    let view = ConsumerPolicySet::build(sources, select, true).unwrap();
    let rules: Vec<_> = view.iter().map(|(s, _)| s.rule).collect();
    assert_eq!(rules.len(), 4);
    assert!(rules[1..].iter().all(|rule| !std::ptr::eq(rules[0], *rule)));
    assert!(rules.iter().any(|r| r.cedar().contains("/other")));
    assert!(
        rules
            .iter()
            .any(|r| r.policy().annotation("id") == Some("different"))
    );
}

#[test]
fn removing_the_source_owner_does_not_pin_its_sibling_statements() {
    let alpha = policy(
        "alpha",
        1,
        &format!("{READ}\n{}", READ.replace("/private", "/sibling")),
    );
    let beta = policy("beta", 1, READ);
    let old = Sources::load(snapshot(1, vec![alpha, beta.clone()]), None).unwrap();
    let shared = &old.parsed[1].as_ref().unwrap().statements[0];
    assert_eq!(shared.owner.as_str(), "alpha");
    let weak = Arc::downgrade(shared);
    let new = Sources::load(snapshot(2, vec![beta]), Some(&old)).unwrap();
    drop(old);
    assert!(weak.upgrade().is_none());
    let view = ConsumerPolicySet::build(new, select, true).unwrap();
    assert_eq!(view.iter().count(), 1);
    assert_eq!(view.iter().next().unwrap().0.rule.cedar(), READ);
}

#[test]
fn changed_source_cannot_skip_schema_or_syntax_checks() {
    let original = policy("alpha", 1, READ);
    let prior = Sources::load(snapshot(1, vec![original.clone()]), None).unwrap();
    let mut invalid = original;
    let PolicySource::Cedar(source) = &mut invalid.template else {
        unreachable!()
    };
    source.schema.revision = Revision::new(99).unwrap();
    for policy in [invalid, policy("beta", 1, &format!("{READ}\ninvalid"))] {
        assert!(matches!(
            Sources::load(snapshot(1, vec![policy]), Some(&prior)),
            Err(PapError::InvalidCedar(_))
        ));
    }
}

#[test]
fn updating_a_shared_owner_rebinds_borrowers_without_retaining_old_rules() {
    let beta = policy("beta", 1, READ);
    let gamma = policy(
        "gamma",
        1,
        &format!("{READ}\n{}", READ.replace("/private", "/gamma")),
    );
    let old = Sources::load(
        snapshot(
            1,
            vec![policy("alpha", 1, READ), beta.clone(), gamma.clone()],
        ),
        None,
    )
    .unwrap();
    let updated = policy("alpha", 2, &READ.replace("/private", "/new"));
    let new = Sources::load(snapshot(2, vec![updated, beta, gamma]), Some(&old)).unwrap();
    let original = &old.parsed[0].as_ref().unwrap().statements[0];
    let replacement = &new.parsed[1].as_ref().unwrap().statements[0];
    assert!(!Arc::ptr_eq(original, replacement));
    assert_eq!(replacement.owner.as_str(), "beta");
    let rebound = &new.parsed[2].as_ref().unwrap().statements;
    assert!(rebound.iter().any(|r| Arc::ptr_eq(r, replacement)));
    assert!(rebound.iter().all(|r| r.owner.as_str() != "alpha"));
    let view = ConsumerPolicySet::build(new, select, true).unwrap();
    let (updated, _) = view.iter().next().unwrap();
    assert_eq!(updated.revision.get(), 2);
    assert!(updated.rule.cedar().contains("/new"));
    assert_eq!(view.iter().count(), 4);
}
