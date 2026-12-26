//! A partial selection must retain its original operation/path pairing and provenance.

use asc_policy_cedar::{
    deployment::{selected_groups, selected_pst},
    schema::embedded_reference,
    selection::{SelectedStatement, ValidatedPolicy, ValidatedStatement},
};
use asc_policy_types::{
    cedar::CedarPolicySource,
    identifiers::{ResourceId, Revision},
    policy::{DeploymentBackend, DeploymentSelection},
};

const HEAD: &str = r#"@id("reports") @message("Reports are protected")
    forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
    when { principal has agentType && principal.agentType == "qoder" }"#;

fn source(clauses: &str) -> CedarPolicySource {
    CedarPolicySource {
        schema: embedded_reference(),
        text: format!("{HEAD} {clauses};"),
    }
}

fn select(source: &CedarPolicySource, allowed: &[&str]) -> SelectedStatement {
    let parsed = ValidatedPolicy::parse(source).unwrap();
    ValidatedStatement {
        policy_id: &ResourceId::new("pol-reports").unwrap(),
        revision: Revision::new(2).unwrap(),
        schema: &source.schema,
        rule: &parsed.statements[0],
    }
    .select_operations(allowed)
}

#[test]
fn original_branch_path_and_combined_guards_survive_deployment() {
    let rule = source(
        r#"when { (context.input.operation == SecCore::WriteOperation::"write" && resource.path == "/a")
        || (context.input.operation == SecCore::WriteOperation::"delete" && resource.path == "/b") }
        unless { resource.path == "/excluded" }"#,
    );
    let SelectedStatement::Fragment { cedar, branches } = select(&rule, &["delete"]) else {
        panic!("expected partial selection");
    };
    assert!(cedar.contains("agentType") && cedar.contains("qoder"));
    assert_eq!(branches.len(), 1);
    assert_eq!(branches[0].clause, 1);
    assert_eq!(branches[0].path, [true, false]);
    assert_eq!(branches[0].operation, "delete");
    let persisted = DeploymentSelection {
        skipped: Vec::new(),
        backend: DeploymentBackend::ActPlane,
        statement_ids: ["policy0".into()].into(),
        session_ids: std::collections::BTreeMap::new(),
        fragments: [("policy0".into(), cedar)].into(),
    };
    let residual = selected_pst(&rule, &persisted).unwrap();
    let (id, replayed) = residual.policies.iter().next().unwrap();
    let text = replayed.to_string();
    assert_eq!(id.to_string(), "policy0");
    assert!(text.contains("delete") && text.contains("/b") && text.contains("/excluded"));
    assert!(text.contains("reports") && text.contains("unless"));
    assert!(text.contains("Reports are protected"));
    assert!(!text.contains(r#""/a""#) && !text.contains("agentType"));
    assert!(!text.contains(r#"WriteOperation::"write""#));
}

#[test]
fn fixed_operation_sets_keep_member_positions_and_exclusions() {
    let rule = source(
        r#"when { resource.path == "/work" && [SecCore::WriteOperation::"rename", SecCore::WriteOperation::"write", SecCore::WriteOperation::"delete"].contains(context.input.operation) }
        unless { resource.path == "/excluded" }"#,
    );
    let SelectedStatement::Fragment { cedar, branches } = select(&rule, &["delete", "write"])
    else {
        panic!("expected a fixed-set projection");
    };
    assert!(cedar.contains("/work") && cedar.contains("/excluded") && cedar.contains("unless"));
    assert!(!cedar.contains("rename"));
    assert_eq!(
        branches
            .iter()
            .map(|b| (b.clause, &b.path[..], b.set_index, b.operation.as_str()))
            .collect::<Vec<_>>(),
        [
            (1, &[true][..], Some(1), "write"),
            (1, &[true][..], Some(2), "delete")
        ]
    );
    assert_eq!(select(&rule, &["setattr"]), SelectedStatement::Unrelated);
    assert_eq!(
        select(&rule, &["rename", "write", "delete"]),
        SelectedStatement::Whole
    );

    for clauses in [
        r#"when { [context.input.operation, SecCore::WriteOperation::"write"].contains(context.input.operation) }"#,
        r#"unless { [SecCore::WriteOperation::"rename"].contains(context.input.operation) }"#,
        r#"when { 9223372036854775807 + 1 > 0 && [SecCore::WriteOperation::"rename"].contains(context.input.operation) }"#,
    ] {
        assert_eq!(
            select(&source(clauses), &["write"]),
            SelectedStatement::Undetermined
        );
    }
}

#[test]
fn preserve_possible_errors_and_unpartitionable_conditions() {
    let only_delete = r#"when { context.input.operation == SecCore::WriteOperation::"delete" }"#;
    assert_eq!(
        select(&source(only_delete), &["write"]),
        SelectedStatement::Unrelated
    );
    let overflow = "when { 9223372036854775807 + 1 > 0 }";
    assert_eq!(
        select(&source(&format!("{overflow} {only_delete}")), &["write"]),
        SelectedStatement::Undetermined
    );
    assert_eq!(
        select(
            &source(
                r#"when { (9223372036854775807 + 1 > 0 && context.input.operation == SecCore::WriteOperation::"delete") || context.input.operation == SecCore::WriteOperation::"write" }"#
            ),
            &["write"]
        ),
        SelectedStatement::Undetermined
    );
    assert_eq!(
        select(
            &source(r#"unless { context.input.operation == SecCore::WriteOperation::"delete" }"#),
            &["write"]
        ),
        SelectedStatement::Undetermined
    );
    assert_eq!(
        select(
            &source(
                r#"when { context.input.operation == SecCore::WriteOperation::"delete" || resource.path == "/any-operation" }"#
            ),
            &["write"]
        ),
        SelectedStatement::Undetermined
    );
}

#[test]
fn dead_right_operands_do_not_obscure_other_write_branches() {
    let write = r#"context.input.operation == SecCore::WriteOperation::"write" && resource.path == "/keep""#;
    let foreign = r#"context.input.operation == SecCore::WriteOperation::"rename""#;
    let unknown = r#"context.input.operation != SecCore::WriteOperation::"write" && context.input.program == "/runtime""#;
    let clauses = format!(
        r#"when {{ ({foreign} && ({unknown})) || ({write}) }} unless {{ resource.path == "/except" }}"#
    );
    let SelectedStatement::Fragment { cedar, branches } = select(&source(&clauses), &["write"])
    else {
        panic!("the right side of a false conjunction is unreachable");
    };
    assert_eq!(branches.len(), 1);
    assert_eq!(branches[0].path, [true, false]);
    assert!(cedar.contains("/keep") && cedar.contains("/except") && cedar.contains("qoder"));
    assert!(!cedar.contains("/runtime"));
    assert_eq!(
        select(
            &source(&format!(
                "when {{ (({unknown}) && {foreign}) || ({write}) }}"
            )),
            &["write"]
        ),
        SelectedStatement::Undetermined
    );
}

#[test]
fn legacy_snapshot_loads_a_whole_rule_and_rejects_inconsistent_fragments() {
    let mut selection: DeploymentSelection =
        serde_json::from_str(r#"{"backend":"actPlane","statementIds":["policy0"]}"#).unwrap();
    let rule = source(r#"when { resource.path == "/a" }"#);
    let original = selected_pst(&rule, &selection).unwrap();
    assert!(
        original
            .policies
            .values()
            .next()
            .unwrap()
            .to_string()
            .contains("/a")
    );
    selection
        .fragments
        .insert("policy0".into(), rule.text.replace("qoder", "cosh"));
    assert!(selected_pst(&rule, &selection).is_err());
    selection
        .fragments
        .insert("policy1".into(), rule.text.clone());
    assert!(selected_pst(&rule, &selection).is_err());
}

#[test]
fn session_fragments_keep_the_exact_subject_until_replay() {
    let qualifier = r#"when { principal has sessionId && principal.sessionId == "A" }"#;
    let rule = CedarPolicySource {
        schema: embedded_reference(),
        text: format!(
            r#"forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.write",
                       resource is SecCore::File)
               when {{ principal has kubernetes && principal.kubernetes.containerName == "agent" }}
               {qualifier}
               when {{ [SecCore::WriteOperation::"rename", SecCore::WriteOperation::"delete"]
                       .contains(context.input.operation) && resource.path like "/work/*" }}
               unless {{ resource.path like "/work/A/*" }};"#
        ),
    };
    let SelectedStatement::Fragment { cedar, .. } = select(&rule, &["delete"]) else {
        panic!("expected a projected delete operation");
    };
    assert!(cedar.contains("sessionId") && cedar.contains("containerName"));
    let mut selection = DeploymentSelection {
        skipped: Vec::new(),
        backend: DeploymentBackend::ActPlane,
        statement_ids: ["policy0".into()].into(),
        fragments: [("policy0".into(), cedar)].into(),
        session_ids: [("policy0".into(), "A".into())].into(),
    };
    let residual = selected_pst(&rule, &selection).unwrap();
    let text = residual.policies.values().next().unwrap().to_string();
    assert!(text.contains("delete") && !text.contains("rename"));
    assert!(text.contains("/work/*") && text.contains("unless") && text.contains("/work/A/*"));
    assert!(!text.contains("sessionId") && !text.contains("containerName"));
    for altered in [
        rule.text.replace(qualifier, ""),
        rule.text.replace("principal has sessionId && ", ""),
        rule.text.replace(r#""A""#, r#""B""#),
    ] {
        selection.fragments.insert("policy0".into(), altered);
        assert!(selected_pst(&rule, &selection).is_err());
    }
}

#[test]
fn replay_rejects_missing_forged_or_mixed_session_ids() {
    let rule = |condition: &str| {
        format!(
            r#"forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.read",
                       resource is SecCore::File)
               when {{ principal has cgroupId && principal.cgroupId == "42" && {condition} }};"#
        )
    };
    let baseline = rule("true");
    let a = rule(r#"principal has sessionId && principal.sessionId == "A""#);
    let b = rule(r#"principal has sessionId && principal.sessionId == "B""#);
    let policy = CedarPolicySource {
        schema: embedded_reference(),
        text: format!("{baseline}{a}{b}"),
    };
    let selection = |ids: &[&str], sessions: &[(&str, &str)]| DeploymentSelection {
        skipped: Vec::new(),
        backend: DeploymentBackend::ActPlane,
        statement_ids: ids.iter().map(|&id| id.to_owned()).collect(),
        fragments: std::collections::BTreeMap::new(),
        session_ids: sessions
            .iter()
            .map(|&(id, session)| (id.to_owned(), session.to_owned()))
            .collect(),
    };
    selected_pst(&policy, &selection(&["policy0"], &[])).unwrap();
    selected_pst(&policy, &selection(&["policy1"], &[("policy1", "A")])).unwrap();
    for invalid in [
        selection(&["policy1"], &[]),
        selection(&["policy0"], &[("policy0", "A")]),
        selection(&["policy1"], &[("policy1", "a")]),
        selection(&["policy0", "policy1"], &[("policy1", "A")]),
        selection(
            &["policy1", "policy2"],
            &[("policy1", "A"), ("policy2", "B")],
        ),
        selection(
            &["policy1", "policy2"],
            &[("policy1", "A"), ("policy2", "A")],
        ),
    ] {
        assert!(selected_pst(&policy, &invalid).is_err(), "{invalid:?}");
    }
}

#[test]
fn admission_groups_interleaved_sessions_without_merging_their_exclusions() {
    let rule = |session: &str| {
        format!(
            r#"forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.read",
                       resource is SecCore::File)
               when {{ principal has cgroupId && principal.cgroupId == "42" &&
                       principal has sessionId && principal.sessionId == "{session}" &&
                       resource.path like "/work/*" }}
               unless {{ resource.path like "/work/{session}/*" }};"#
        )
    };
    let a = rule("A");
    let b = rule("B");
    let baseline = a.replace(
        r#"principal has sessionId && principal.sessionId == "A" &&"#,
        "",
    );
    let policy = CedarPolicySource {
        schema: embedded_reference(),
        text: format!("{b}{baseline}{a}{b}"),
    };
    let mut selection = DeploymentSelection {
        backend: DeploymentBackend::ActPlane,
        statement_ids: (0..4).map(|i| format!("policy{i}")).collect(),
        session_ids: [
            ("policy0".into(), "B".into()),
            ("policy2".into(), "A".into()),
            ("policy3".into(), "B".into()),
        ]
        .into(),
        fragments: std::collections::BTreeMap::new(),
        skipped: Vec::new(),
    };
    let groups = selected_groups(&policy, &selection).unwrap();
    let ids: Vec<Vec<_>> = groups
        .iter()
        .map(|group| group.policies.keys().map(|id| id.0.as_str()).collect())
        .collect();
    assert_eq!(
        ids,
        [vec!["policy1"], vec!["policy2"], vec!["policy0", "policy3"]]
    );
    for (group, session) in groups[1..].iter().zip(["A", "B"]) {
        for policy in group.policies.values() {
            assert!(policy.to_string().contains(&format!("/work/{session}/*")));
        }
    }
    assert!(selected_pst(&policy, &selection).is_err());
    selection.fragments.insert("policy0".into(), a);
    assert!(selected_groups(&policy, &selection).is_err());
    selection.fragments.clear();
    selection.session_ids.remove("policy2");
    assert!(selected_groups(&policy, &selection).is_err());
}
