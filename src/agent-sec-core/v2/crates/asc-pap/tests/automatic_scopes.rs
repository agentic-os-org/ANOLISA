//! Exercise the same PAP planning pass and `SQLite` admission transaction as the daemon.
use std::collections::BTreeMap;
use std::sync::{Arc, Mutex, mpsc};

use asc_foundation_types::{ResourceId, Revision};
use asc_pap::{PapError, PapRepository, PapService, ScopeDiscovery, ScopeDiscoverySeed};
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use asc_policy_types::authoring::PolicySource;
use asc_policy_types::binding::BindingStatus;
use asc_policy_types::cedar::{CedarPolicySource, CedarSchemaReference};
use asc_policy_types::process_discovery::ProcessIdentity;
use asc_policy_types::scope::ProcessMatcher;

const SELECTORS: &[asc_policy_cedar::deployment::DeploymentSelector] = &[
    asc_policy_translator_agentsight::selection::SELECTOR,
    asc_gateway_plan::selection::SELECTOR,
];

struct Discovery;
impl ScopeDiscovery for Discovery {
    fn start(&self, _: &ScopeDiscoverySeed) -> Result<(), PapError> {
        Ok(())
    }
    fn stop(&self, _: &ResourceId) -> Result<(), PapError> {
        Ok(())
    }
}

fn file(path: &str) -> PolicySource {
    PolicySource::Cedar(CedarPolicySource {
        schema: CedarSchemaReference {
            schema_id: ResourceId::new(asc_policy_cedar::schema::SCHEMA_ID).unwrap(),
            revision: Revision::new(3).unwrap(),
        },
        text: format!(
            r#"forbid(principal is SecCore::Subject, action == SecCore::Action::"file.read",resource is SecCore::File)
        when {{principal has agentType && principal.agentType == "qoder" && principal has ownerUid && principal.ownerUid == 1000}}
        when {{resource.path == "{path}"}};"#
        ),
    })
}

#[test]
fn mixed_file_rules_pin_only_the_bare_statement_for_manual_assignment() {
    for add_targeted_rule in [false, true] {
        let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
        let pap = PapService::new(repo)
            .with_scope_discovery(Arc::new(Discovery))
            .with_automatic_scopes(
                Ok(BTreeMap::from([(
                    "qoder".into(),
                    ProcessMatcher::Name {
                        process_name: "qoder".into(),
                    },
                )])),
                SELECTORS,
                || {},
            );
        let PolicySource::Cedar(mut policy) = file("/work/B") else {
            unreachable!()
        };
        let subjectless = r#"
            forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
            when { resource.path == "/work/A" &&
                   context.input.operation == SecCore::WriteOperation::"delete" };"#;
        let type_only = r#"@id("subject-only")
            forbid(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { resource.path == "/work/C" && context.input.program == "/bin/cat" };"#;
        policy.text = if add_targeted_rule {
            format!("{subjectless}\n{}\n{type_only}", policy.text)
        } else {
            format!("{subjectless}\n{type_only}")
        };
        let saved = pap
            .create_policy("file restrictions", &PolicySource::Cedar(policy))
            .unwrap();
        pap.recover_scopes().unwrap();
        let details = pap
            .policy_details(&saved.policy_id, saved.revision)
            .unwrap();
        assert!(
            details
                .automatic_diagnostics
                .iter()
                .all(|entry| entry.state != "unassigned")
        );
        let manual = asc_pap::manual_snapshot(saved.clone()).unwrap();
        let PolicySource::Cedar(source) = manual.template else {
            unreachable!()
        };
        assert!(source.text.contains("/work/A"));
        assert!(!source.text.contains("/work/B"));
        assert!(!source.text.contains("/work/C"));
        let scopes = pap.list_scopes(10, 0).unwrap().items;
        assert_eq!(scopes.len(), usize::from(add_targeted_rule));
        if let Some(scope) = scopes.first() {
            let selected = scope.policy_snapshots[0].deployment.as_ref().unwrap();
            assert_eq!(selected.statement_ids, ["policy1".to_owned()].into());
        }
    }
}

fn unlowerable_file() -> PolicySource {
    let PolicySource::Cedar(mut source) = file("/new") else {
        unreachable!()
    };
    source.text = source.text.replace(
        "resource.path ==",
        r#"context.input.program == "/bin/cat" && resource.path =="#,
    );
    PolicySource::Cedar(source)
}

#[test]
fn agentsight_skips_file_permits_without_binding_them() {
    use asc_policy_translator_agentsight::AgentSightTranslator;
    use asc_policy_types::{binding::SkippedStatement, target::TranslationOutcome};

    let (pap, repo) = automatic_file_service();
    let PolicySource::Cedar(mut source) = file("/protected") else {
        unreachable!()
    };
    let forbid = source.text.clone();
    let permit = forbid
        .replace("forbid(", "permit(")
        .replace("/protected", "/allowed");
    let other_uid = permit.replace("1000", "1001");
    let any_uid = permit.replace(
        " && principal has ownerUid && principal.ownerUid == 1000",
        "",
    );
    let process = r#"permit(principal, action == SecCore::Action::"process.spawn", resource is SecCore::Process);"#;
    source.text = format!("{process}\n@id(\"allow-read\") {permit}\n{other_uid}\n{any_uid}");
    let policy = pap
        .create_policy("files", &PolicySource::Cedar(source.clone()))
        .unwrap();
    pap.recover_scopes().unwrap();
    assert!(pap.list_scopes(10, 0).unwrap().items.is_empty());
    let details = pap
        .policy_details(&policy.policy_id, policy.revision)
        .unwrap();
    let skipped_ids: std::collections::BTreeSet<_> = details
        .automatic_diagnostics
        .iter()
        .filter(|d| d.state == "skipped" && d.reason.as_deref() == Some("UNSUPPORTED_EFFECT"))
        .flat_map(|d| &d.statement_ids)
        .map(String::as_str)
        .collect();
    assert_eq!(skipped_ids, ["policy1", "policy2", "policy3"].into());

    source.text.push_str(&forbid);
    let policy = pap
        .update_policy(&policy.policy_id, "files", &PolicySource::Cedar(source))
        .unwrap();
    pap.recover_scopes().unwrap();
    let scopes = pap.list_scopes(10, 0).unwrap().items;
    assert_eq!(scopes.len(), 1);
    let scope = &scopes[0];
    let snapshot = &scope.policy_snapshots[0];
    assert_eq!(snapshot.revision, policy.revision);
    let selection = snapshot.deployment.as_ref().unwrap();
    assert_eq!(selection.statement_ids, ["policy4".to_owned()].into());
    let expected = ["policy1", "policy3"].map(|id| SkippedStatement {
        statement_id: id.into(),
        code: "UNSUPPORTED_EFFECT".into(),
        session_id: None,
    });
    assert_eq!(selection.skipped, expected);

    let process = ProcessIdentity {
        boot_id: "boot".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let bindings = repo
        .sync_observed_scope_instances(
            &scope.scope_id,
            std::slice::from_ref(&process),
            &BTreeMap::from([(process.clone(), 1000)]),
            repo.automatic_scope_generation(&scope.scope_id).unwrap(),
        )
        .unwrap();
    assert_eq!(bindings.len(), 1);
    let binding = &bindings[0].binding.spec;
    let PolicySource::Cedar(pinned) = &binding.policy.template else {
        unreachable!()
    };
    let files = asc_policy_cedar::deployment::selected_pst(pinned, selection).unwrap();
    let outcome = AgentSightTranslator
        .translate_cedar_pst(binding, &files)
        .unwrap();
    assert_eq!(outcome, AgentSightTranslator.translate(binding).unwrap());
    let TranslationOutcome::Partial(plan, skipped) = outcome else {
        panic!("expected a deployable plan with the matching file permit reported");
    };
    assert_eq!(skipped, expected);
    let plan: asc_policy_translator_agentsight::AgentSightBindingPlan =
        serde_json::from_slice(&plan.content).unwrap();
    let file_plan: serde_json::Value = serde_json::from_str(&plan.policy.content).unwrap();
    let targets = file_plan["targets"].as_array().unwrap();
    assert_eq!(targets.len(), 1);
    assert_eq!(targets[0]["path"], "/protected");
}

#[test]
fn unlowerable_file_revision_withdraws_its_previous_assignment() {
    let (pap, repo) = automatic_file_service();
    let saved = pap.create_policy("targeted", &file("/old")).unwrap();
    pap.recover_scopes().unwrap();
    let scope = pap.list_scopes(10, 0).unwrap().items.pop().unwrap();
    let updated = pap
        .update_policy(&saved.policy_id, "targeted", &unlowerable_file())
        .unwrap();
    pap.recover_scopes().unwrap();
    assert_eq!(pap.get_scope(&scope.scope_id), Err(PapError::NotFound));
    let diagnostics = pap
        .policy_details(&updated.policy_id, updated.revision)
        .unwrap()
        .automatic_diagnostics;
    assert!(diagnostics.iter().any(|d| {
        d.reason
            .as_ref()
            .is_some_and(|reason| reason.contains("CEDAR_RULE_0"))
    }));

    let sibling = pap.create_policy("sibling", &file("/sibling")).unwrap();
    pap.recover_scopes().unwrap();
    let snapshots = pap.get_scope(&scope.scope_id).unwrap().policy_snapshots;
    assert_eq!(snapshots.len(), 1);
    assert_eq!(snapshots[0].policy_id, sibling.policy_id);
    let process = ProcessIdentity {
        boot_id: "boot".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let binding = repo
        .sync_observed_scope_instances(
            &scope.scope_id,
            std::slice::from_ref(&process),
            &BTreeMap::from([(process.clone(), 1000)]),
            repo.automatic_scope_generation(&scope.scope_id).unwrap(),
        )
        .unwrap()
        .into_iter()
        .find(|r| r.binding.spec.policy.policy_id == sibling.policy_id)
        .unwrap();
    assert!(
        repo.fail_pending_binding(&binding, asc_pap::EnqueueError::Full)
            .unwrap()
    );
    assert!(matches!(
        pap.retry_scope(&scope.scope_id),
        Err(PapError::InvalidCedar(_))
    ));
    assert_eq!(
        pap.get_binding(&binding.binding.spec.binding_id)
            .unwrap()
            .status
            .phase,
        BindingStatus::PendingApply
    );
    pap.delete_policy_revision(&updated.policy_id, updated.revision)
        .unwrap();
    pap.recover_scopes().unwrap();
    let snapshots = pap.get_scope(&scope.scope_id).unwrap().policy_snapshots;
    assert_eq!(snapshots.len(), 1);
    assert_eq!(snapshots[0].policy_id, sibling.policy_id);
}

#[test]
fn unsupported_file_revision_retires_only_its_binding_without_another_observation() {
    use asc_policy_repository::{
        BindingStateRepository, BindingStateWrite, Deployment, WriteResult,
    };
    use asc_policy_types::target::{Presence, TargetRef};

    let (pap, repo) = automatic_file_service();
    let old = pap.create_policy("updated", &file("/old")).unwrap();
    let sibling = pap.create_policy("sibling", &file("/sibling")).unwrap();
    pap.recover_scopes().unwrap();
    let scope = pap.list_scopes(1, 0).unwrap().items.remove(0);
    let process = ProcessIdentity {
        boot_id: "boot".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let bindings = repo
        .sync_observed_scope_instances(
            &scope.scope_id,
            std::slice::from_ref(&process),
            &BTreeMap::from([(process.clone(), 1000)]),
            repo.automatic_scope_generation(&scope.scope_id).unwrap(),
        )
        .unwrap();
    assert_eq!(bindings.len(), 2);
    let mut ready = BTreeMap::new();
    for receipt in bindings {
        let spec = &receipt.binding.spec;
        let before = repo.get_binding_state(&spec.binding_id).unwrap().unwrap();
        let mut deployed = before.clone();
        deployed.binding.status.phase = BindingStatus::Ready;
        deployed.deployments.push(Deployment {
            target: TargetRef {
                route: "agentsight".into(),
                id: spec.binding_id.to_string(),
                cleanup: vec![1],
            },
            revision: spec.binding_revision,
            presence: Presence::Present,
            last_confirmed: Some(Presence::Present),
        });
        assert!(matches!(
            repo.compare_exchange_binding_state(&before, &BindingStateWrite::new(deployed))
                .unwrap(),
            WriteResult::Applied(_)
        ));
        let snapshot = repo.get_binding_state(&spec.binding_id).unwrap().unwrap();
        ready.insert(spec.policy.policy_id.clone(), snapshot);
    }
    let PolicySource::Cedar(mut source) = file("/new") else {
        unreachable!()
    };
    source.text = source.text.replace("file.read", "file.exec");
    let new = pap
        .update_policy(&old.policy_id, "updated", &PolicySource::Cedar(source))
        .unwrap();
    pap.recover_scopes().unwrap();
    let active = pap.get_scope(&scope.scope_id).unwrap();
    assert_eq!(active.policy_snapshots.len(), 1);
    assert_eq!(active.policy_snapshots[0].policy_id, sibling.policy_id);
    assert!(
        pap.policy_details(&new.policy_id, new.revision)
            .unwrap()
            .automatic_diagnostics
            .iter()
            .any(|d| d.state == "unassigned")
    );
    pap.sweep_deleting_scopes().unwrap();
    let kept = &ready[&sibling.policy_id];
    assert_eq!(
        repo.get_binding_state(&kept.binding.spec.binding_id)
            .unwrap()
            .as_ref(),
        Some(kept)
    );
    let old = &ready[&old.policy_id];
    let withdrawn = repo
        .get_binding_state(&old.binding.spec.binding_id)
        .unwrap()
        .unwrap();
    assert_eq!(withdrawn.binding.status.phase, BindingStatus::PendingDelete);
    assert_eq!(withdrawn.deployments, old.deployments);
}

#[test]
fn failed_file_policy_does_not_block_a_siblings_update_or_withdrawal() {
    let (pap, _) = automatic_file_service();
    let a = pap.create_policy("A", &file("/first")).unwrap();
    pap.recover_scopes().unwrap();
    let id = pap.list_scopes(1, 0).unwrap().items.remove(0).scope_id;
    let b = pap.create_policy("B", &unlowerable_file()).unwrap();
    let updated = pap
        .update_policy(&a.policy_id, "A", &file("/updated"))
        .unwrap();
    pap.recover_scopes().unwrap();
    let snapshots = pap.get_scope(&id).unwrap().policy_snapshots;
    assert_eq!(snapshots.len(), 1);
    assert_eq!(snapshots[0].policy_id, a.policy_id);
    assert_eq!(snapshots[0].revision, updated.revision);
    let diagnostics = pap
        .policy_details(&a.policy_id, updated.revision)
        .unwrap()
        .automatic_diagnostics;
    assert_eq!(diagnostics.len(), 1);
    assert_eq!(diagnostics[0].state, "waitingForProcess");
    let check_b = || {
        let rows = pap
            .policy_details(&b.policy_id, b.revision)
            .unwrap()
            .automatic_diagnostics;
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].scope_id.as_ref(), Some(&id));
        assert_eq!(rows[0].state, "failed");
        assert!(rows[0].reason.as_ref().unwrap().contains("CEDAR_RULE_0"));
    };
    check_b();
    pap.delete_policy_revision(&a.policy_id, updated.revision)
        .unwrap();
    for _ in 0..2 {
        pap.recover_scopes().unwrap();
        assert_eq!(pap.get_scope(&id), Err(PapError::NotFound));
        check_b();
    }
}

#[test]
fn stale_file_assignment_cannot_be_republished_even_when_it_is_still_stored() {
    let (pap, repo) = automatic_file_service();
    let policy = pap.create_policy("file", &file("/old")).unwrap();
    pap.recover_scopes().unwrap();
    let serving = pap.list_scopes(1, 0).unwrap().items.pop().unwrap();
    let id = &serving.scope_id;
    pap.update_policy(&policy.policy_id, "file", &file("/new"))
        .unwrap();
    assert_eq!(
        repo.validate_automatic_scopes(
            &asc_pap::ScopePublication::from([(
                id.clone(),
                asc_pap::ScopeUpdate {
                    expected: Some(serving.clone()),
                    candidate: Some(serving.clone()),
                }
            )]),
            &repo.automatic_source_revisions().unwrap(),
        ),
        Err(PapError::ReferencedPolicyRevisionNotFound),
    );
}

#[test]
fn superseded_file_policy_withdraws_while_its_scope_remains_over_capacity() {
    let (pap, repo) = automatic_file_service();
    let source = file("/protected");
    let a = pap.create_policy("A", &source).unwrap();
    for i in 1..32 {
        pap.create_policy(&format!("sibling {i}"), &source).unwrap();
    }
    pap.sweep_deleting_scopes().unwrap();
    let mut serving = pap.list_scopes(1, 0).unwrap().items.pop().unwrap();
    let id = &serving.scope_id;
    assert_eq!(serving.policy_snapshots.len(), 32);

    let existing = ProcessIdentity {
        boot_id: "boot".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let observe = |processes: &[ProcessIdentity]| {
        let owners = processes.iter().cloned().map(|p| (p, 1000)).collect();
        repo.sync_observed_scope_instances(
            id,
            processes,
            &owners,
            repo.automatic_scope_generation(id).unwrap(),
        )
        .unwrap()
    };
    let a_binding = observe(std::slice::from_ref(&existing))
        .into_iter()
        .find(|r| r.binding.spec.policy.policy_id == a.policy_id)
        .unwrap()
        .binding
        .spec
        .binding_id;
    let extra = pap.create_policy("extra", &source).unwrap();
    let waiting = pap.create_policy("waiting", &source).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(pap.get_scope(id).unwrap(), serving);

    let updated = pap.update_policy(&a.policy_id, "A", &file("/new")).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    serving
        .policy_snapshots
        .retain(|p| p.policy_id != a.policy_id);
    assert_eq!(pap.get_scope(id).unwrap(), serving);
    for policy in [&extra, &waiting, &updated] {
        let rows = pap
            .policy_details(&policy.policy_id, policy.revision)
            .unwrap()
            .automatic_diagnostics;
        assert!(rows.iter().any(|row| {
            row.state == "failed"
                && row
                    .reason
                    .as_ref()
                    .is_some_and(|reason| reason.contains("32"))
        }));
    }
    assert!(matches!(
        pap.retry_scope(id),
        Err(PapError::InvalidScope(_))
    ));

    let new = ProcessIdentity {
        pid: 32,
        ..existing.clone()
    };
    let changes = observe(&[existing, new.clone()]);
    assert_eq!(
        pap.get_binding(&a_binding).unwrap().status.phase,
        BindingStatus::PendingDelete
    );
    let new_ids: std::collections::BTreeSet<_> = changes
        .iter()
        .filter(|r| r.binding.spec.scope.instance.process().unwrap() == &new)
        .map(|r| &r.binding.spec.policy.policy_id)
        .collect();
    assert_eq!(
        new_ids,
        serving
            .policy_snapshots
            .iter()
            .map(|p| &p.policy_id)
            .collect()
    );

    pap.delete_policy_revision(&updated.policy_id, updated.revision)
        .unwrap();
    pap.delete_policy_revision(&extra.policy_id, extra.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let admitted = pap.get_scope(id).unwrap().policy_snapshots;
    assert_eq!(admitted.len(), 32);
    assert!(admitted.iter().any(|p| p.policy_id == waiting.policy_id));
}

#[test]
fn running_instance_follows_current_revision_and_new_policy_waits_for_fresh_uid() {
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let (wake, notifications) = mpsc::sync_channel(1);
    let pap = PapService::new(repo.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            move || {
                let _ = wake.try_send(());
            },
        );
    let a = pap.create_policy("file A", &file("/work/A")).unwrap();
    notifications.try_recv().unwrap();
    pap.recover_scopes().unwrap();
    let scope = pap.list_scopes(10, 0).unwrap().items.pop().unwrap();
    assert!(pap.delete_scope(&scope.scope_id).is_err());
    let instance = ProcessIdentity {
        boot_id: "boot1".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let selected = std::slice::from_ref(&instance);
    let first = repo.automatic_scope_generation(&scope.scope_id).unwrap();
    assert_eq!(first, Some(1));
    assert!(
        repo.sync_observed_scope_instances(&scope.scope_id, selected, &BTreeMap::new(), first)
            .unwrap()
            .is_empty()
    );
    let verified = BTreeMap::from([(instance.clone(), 1000)]);
    let original = repo
        .sync_observed_scope_instances(&scope.scope_id, selected, &verified, first)
        .unwrap()
        .pop()
        .unwrap()
        .binding
        .spec;
    let revised = pap
        .update_policy(&a.policy_id, "file A", &file("/work/B"))
        .unwrap();
    let b = pap.create_policy("file B", &file("/work/C")).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let current = repo.automatic_scope_generation(&scope.scope_id).unwrap();
    assert_eq!(current, Some(2));
    assert_eq!(
        repo.sync_observed_scope_instances(&scope.scope_id, selected, &verified, first),
        Err(PapError::Conflict)
    );
    let updated = repo
        .sync_observed_scope_instances(&scope.scope_id, selected, &BTreeMap::new(), current)
        .unwrap()
        .pop()
        .unwrap()
        .binding
        .spec;
    assert_eq!(updated.binding_id, original.binding_id);
    assert_eq!(updated.binding_revision.get(), 2);
    assert_eq!(updated.policy.revision, revised.revision);
    assert_eq!(pap.list_bindings(10, 0).unwrap().total, 1);
    let new = repo
        .sync_observed_scope_instances(&scope.scope_id, selected, &verified, current)
        .unwrap()
        .pop()
        .unwrap()
        .binding
        .spec;
    assert_eq!(new.policy.policy_id, b.policy_id);
    pap.delete_policy_revision(&a.policy_id, revised.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let remaining = repo.get_scope(&scope.scope_id).unwrap();
    assert_eq!(remaining.policy_snapshots.len(), 1);
    let after_delete = repo.automatic_scope_generation(&scope.scope_id).unwrap();
    assert_eq!(
        pap.get_binding(&original.binding_id).unwrap().status.phase,
        BindingStatus::PendingDelete
    );
    assert!(
        repo.sync_observed_scope_instances(&scope.scope_id, selected, &verified, after_delete)
            .unwrap()
            .is_empty()
    );
}

#[test]
fn discovery_requeues_transient_apply_failures_and_keeps_a_rejected_revision_failed() {
    use asc_policy_repository::{BindingStateRepository, BindingStateWrite, WriteResult};
    use asc_policy_types::target::{Failure, FailureKind};

    let (pap, repo) = automatic_file_service();
    pap.create_policy("file", &file("/work/A")).unwrap();
    pap.recover_scopes().unwrap();
    let id = pap.list_scopes(1, 0).unwrap().items.remove(0).scope_id;
    let process = ProcessIdentity {
        boot_id: "boot".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let generation = repo.automatic_scope_generation(&id).unwrap();
    let uids = BTreeMap::from([(process.clone(), 1000)]);
    let scan = || {
        repo.sync_observed_scope_instances(&id, std::slice::from_ref(&process), &uids, generation)
            .unwrap()
    };
    let spec = scan().remove(0).binding.spec;
    for (kind, code, recoverable) in [
        (FailureKind::Retryable, "TRANSPORT_UNAVAILABLE", true),
        (FailureKind::Rejected, "RECONCILE_QUEUE_FULL", true),
        (FailureKind::Rejected, "AGENTSIGHT_BINDING_CONFLICT", true),
        (FailureKind::Rejected, "INVALID_CEDAR_POLICY", false),
    ] {
        let before = repo.get_binding_state(&spec.binding_id).unwrap().unwrap();
        let mut failed = before.clone();
        failed.binding.status.phase = BindingStatus::ApplyFailed;
        failed.binding.status.error = Some(Failure::new(kind, code));
        assert!(matches!(
            repo.compare_exchange_binding_state(&before, &BindingStateWrite::new(failed)),
            Ok(WriteResult::Applied(_))
        ));
        assert!(
            repo.sync_observed_scope_instances(
                &id,
                std::slice::from_ref(&process),
                &BTreeMap::new(),
                generation,
            )
            .unwrap()
            .is_empty()
        );
        let changed = scan();
        assert_eq!(changed.len(), usize::from(recoverable));
        if recoverable {
            assert_eq!(changed[0].binding.spec, spec);
            assert_eq!(changed[0].binding.status.phase, BindingStatus::PendingApply);
        } else {
            assert_eq!(
                pap.get_binding(&spec.binding_id).unwrap().status.phase,
                BindingStatus::ApplyFailed
            );
        }
        assert!(scan().is_empty());
    }
}

#[test]
fn broken_mappings_keep_admitted_scopes_pending_without_starting_discovery() {
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let ready = PapService::new(repo.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    let policy = ready.create_policy("Qoder file", &file("/work/A")).unwrap();
    let sibling = ready.create_policy("Sibling", &file("/work/B")).unwrap();
    ready.recover_scopes().unwrap();
    let admitted = ready.list_scopes(10, 0).unwrap().items.pop().unwrap();

    let process = ProcessIdentity {
        boot_id: "boot".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let bindings = repo
        .sync_observed_scope_instances(
            &admitted.scope_id,
            std::slice::from_ref(&process),
            &BTreeMap::from([(process.clone(), 1000)]),
            repo.automatic_scope_generation(&admitted.scope_id).unwrap(),
        )
        .unwrap();

    let reason = "invalid agent-types.json";
    let paused = PapService::new(repo).with_automatic_scopes(
        Err::<BTreeMap<_, _>, _>(reason.into()),
        SELECTORS,
        || {},
    );
    paused.recover_scopes().unwrap();
    paused.sweep_deleting_scopes().unwrap();
    assert_eq!(paused.get_scope(&admitted.scope_id).unwrap(), admitted);
    assert!(
        paused
            .retry_scope(&admitted.scope_id)
            .unwrap_err()
            .to_string()
            .contains(reason)
    );
    let details = paused
        .policy_details(&policy.policy_id, policy.revision)
        .unwrap();
    assert_eq!(details.automatic_diagnostics.len(), 1);
    assert_eq!(
        details.automatic_diagnostics[0].reason.as_deref(),
        Some(reason)
    );
    paused
        .update_policy(&policy.policy_id, "Qoder file", &file("/work/new"))
        .unwrap();
    paused.sweep_deleting_scopes().unwrap();
    let remaining = paused
        .get_scope(&admitted.scope_id)
        .unwrap()
        .policy_snapshots;
    assert_eq!(remaining.len(), 1);
    assert_eq!(remaining[0].policy_id, sibling.policy_id);
    assert_eq!(bindings.len(), 2);
    for receipt in &bindings {
        let binding = paused
            .get_binding(&receipt.binding.spec.binding_id)
            .unwrap();
        if binding.spec.policy.policy_id == policy.policy_id {
            assert_eq!(binding.status.phase, BindingStatus::PendingDelete);
        } else {
            assert_eq!(binding.status, receipt.binding.status);
        }
    }

    // The Scope can be persisted before its discovery worker updates this Binding.
    ready
        .update_policy(&sibling.policy_id, "Sibling", &file("/work/revised"))
        .unwrap();
    ready.recover_scopes().unwrap();
    let latest = ready.get_scope(&admitted.scope_id).unwrap();
    let peer = bindings
        .iter()
        .find(|r| r.binding.spec.policy.policy_id == sibling.policy_id)
        .unwrap();
    assert!(latest.policy_snapshots.iter().any(
        |p| p.policy_id == sibling.policy_id && p.revision > peer.binding.spec.policy.revision
    ));
    paused.recover_scopes().unwrap();
    assert_eq!(
        paused
            .get_binding(&peer.binding.spec.binding_id)
            .unwrap()
            .status
            .phase,
        BindingStatus::PendingDelete
    );
}

#[test]
fn a_policy_without_a_mapping_is_saved_and_recovers_when_the_integration_is_configured() {
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = PapService::new(repo.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(Ok(BTreeMap::new()), SELECTORS, || {});
    let policy = pap.create_policy("qoder", &file("/work/A")).unwrap();
    pap.recover_scopes().unwrap();
    assert!(pap.list_scopes(10, 0).unwrap().items.is_empty());
    assert!(
        pap.policy_details(&policy.policy_id, policy.revision)
            .unwrap()
            .automatic_diagnostics
            .iter()
            .any(|d| d.policy_id == policy.policy_id
                && d.reason.as_ref().unwrap().contains("no process matcher"))
    );
    let restarted = PapService::new(repo)
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    restarted.recover_scopes().unwrap();
    restarted.sweep_deleting_scopes().unwrap();
    assert_eq!(restarted.list_scopes(10, 0).unwrap().total, 1);
    restarted
        .delete_policy_revision(&policy.policy_id, policy.revision)
        .unwrap();
    restarted.recover_scopes().unwrap();
    assert!(restarted.list_scopes(10, 0).unwrap().items.is_empty());
}

struct Gateway {
    repo: Arc<SqlitePolicyRepository>,
    rejected: std::sync::atomic::AtomicBool,
    revoked: Mutex<Vec<ResourceId>>,
}
impl asc_pap::CredentialRegistration for Gateway {
    fn register(
        &self,
        source: &CedarPolicySource,
    ) -> Result<Vec<asc_policy_types::policy::CredentialBinding>, PapError> {
        Ok(asc_policy_cedar::http::registrations(source)
            .unwrap()
            .into_iter()
            .map(|r| asc_policy_types::policy::CredentialBinding {
                pair_id: format!("pair-{}", r.rule_id),
                rule_id: r.rule_id,
            })
            .collect())
    }
}
use asc_policy_types::scope::PreparedScope;
impl asc_pap::ScopeExecution for Gateway {
    fn publish_automatic(
        &self,
        updates: &asc_pap::ScopePublication,
        sources: &[(ResourceId, Revision)],
    ) -> Result<(), PapError> {
        if self.rejected.load(std::sync::atomic::Ordering::Relaxed) {
            for serving in updates
                .values()
                .filter_map(|update| update.expected.as_ref())
            {
                if serving.has_superseded_policy(sources) {
                    self.revoke(serving)?;
                }
            }
            return Err(PapError::Unavailable);
        }
        self.repo.replace_automatic_scopes(updates, sources)
    }
    fn validate(&self, _: &PreparedScope) -> Result<(), PapError> {
        Ok(())
    }
    fn prepare(&self, _: &PreparedScope) -> Result<(), PapError> {
        Ok(())
    }
    fn restore(&self, _: &PreparedScope) -> Result<(), PapError> {
        Ok(())
    }
    fn revoke(&self, scope: &PreparedScope) -> Result<(), PapError> {
        self.revoked.lock().unwrap().push(scope.scope_id.clone());
        Ok(())
    }
    fn release(&self, _: &ResourceId) -> Result<(), PapError> {
        Ok(())
    }
}

fn credential(rule: &str, uid: u32) -> PolicySource {
    let PolicySource::Cedar(mut source) = file("/unused") else {
        unreachable!()
    };
    source.text = format!(
        r#"@id("{rule}") @modify("inject_credential")
        @real_token_file("/secure/{rule}-real") @fake_token_file("/secure/{rule}-fake")
        @inject_header("Authorization") @inject_format("auto") @response_rewrite("true")
        permit(principal is SecCore::Subject,action == SecCore::Action::"network.send",resource is SecCore::HttpEndpoint)
        when {{principal has agentType && principal.agentType == "qoder" && principal has ownerUid && principal.ownerUid == {uid}}}
        when {{resource.host == "{rule}.example.com" && context.input.scheme == "https"}};"#
    );
    PolicySource::Cedar(source)
}

#[test]
fn a_gateway_admission_error_does_not_block_the_file_rule_in_the_same_revision() {
    use asc_policy_types::policy::DeploymentBackend;

    let (pap, repo) = automatic_file_service();
    let gateway = Arc::new(Gateway {
        repo,
        rejected: false.into(),
        revoked: Mutex::default(),
    });
    let pap = pap
        .with_credential_registration(gateway.clone())
        .with_scope_execution(gateway);
    let PolicySource::Cedar(mut source) = credential("service", 1000) else {
        unreachable!()
    };
    source.text = source
        .text
        .replace("};", r#"} unless { context.input.path == "/private" };"#);
    let PolicySource::Cedar(files) = file("/restricted") else {
        unreachable!()
    };
    source.text.push_str(&files.text);
    let template = PolicySource::Cedar(source.clone());
    assert!(PapService::<SqlitePolicyRepository>::source_uses_credentials(&template).unwrap());
    let saved = pap.create_policy("mixed", &template).unwrap();
    assert_eq!(
        pap.update_file_policy(&saved.policy_id, "mixed", &template),
        Err(PapError::CredentialAuthorityRequired)
    );
    assert_eq!(saved.template, template);
    assert_eq!(saved.credential_bindings.len(), 1);
    pap.recover_scopes().unwrap();
    let scopes = pap.list_scopes(10, 0).unwrap().items;
    assert_eq!(scopes.len(), 2);
    for scope in scopes {
        let snapshot = &scope.policy_snapshots[0];
        assert_eq!(snapshot.revision, saved.revision);
        let selection = snapshot.deployment.as_ref().unwrap();
        match selection.backend {
            DeploymentBackend::ActPlane => {
                assert_eq!(selection.statement_ids, ["policy1".to_owned()].into());
                let view = asc_policy_cedar::deployment::selected_pst(&source, selection).unwrap();
                asc_policy_translator_agentsight::validate_file_protection(&view).unwrap();
            }
            DeploymentBackend::Gateway => {
                assert_eq!(selection.statement_ids, ["policy0".to_owned()].into());
                assert!(
                    asc_gateway_plan::compile_scope(&scope)
                        .unwrap_err()
                        .to_string()
                        .contains("unless")
                );
            }
        }
    }
}

#[test]
fn rejected_gateway_publication_withdraws_superseded_and_deleted_grants() {
    use std::sync::atomic::Ordering;
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let gateway = Arc::new(Gateway {
        repo: repo.clone(),
        rejected: true.into(),
        revoked: Mutex::default(),
    });
    let pap = PapService::new(repo.clone())
        .with_credential_registration(gateway.clone())
        .with_scope_execution(gateway.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    let a = pap.create_policy("A", &credential("one", 1000)).unwrap();
    pap.recover_scopes().unwrap();
    let failed = pap
        .policy_details(&a.policy_id, a.revision)
        .unwrap()
        .automatic_diagnostics
        .pop()
        .unwrap();
    assert_eq!(failed.state, "failed");
    let id = failed.scope_id.unwrap();
    assert!(id.as_str().len() <= 63);
    assert_eq!(repo.get_scope(&id), Err(PapError::NotFound));
    assert!(pap.scope_for_retry(&id).unwrap().uses_credentials());
    gateway.rejected.store(false, Ordering::Relaxed);
    pap.retry_scope(&id).unwrap();
    let b = pap.create_policy("B", &credential("two", 1000)).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(repo.get_scope(&id).unwrap().policy_snapshots.len(), 2);
    gateway.rejected.store(true, Ordering::Relaxed);
    pap.update_policy(&b.policy_id, "B", &credential("renamed", 1000))
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(
        std::mem::take(&mut *gateway.revoked.lock().unwrap()),
        vec![id.clone()]
    );
    pap.delete_policy_revision(&a.policy_id, a.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(*gateway.revoked.lock().unwrap(), vec![id.clone()]);
    gateway.rejected.store(false, Ordering::Relaxed);
    let repaired = pap.retry_scope(&id).unwrap();
    assert_eq!(repaired.policy_snapshots.len(), 1);
    assert_eq!(repaired.policy_snapshots[0].policy_id, b.policy_id);
}

#[test]
fn moving_one_grant_from_a_shared_scope_keeps_the_other_grant_and_rejects_stale_snapshots() {
    use std::sync::atomic::Ordering;
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let gateway = Arc::new(Gateway {
        repo: repo.clone(),
        rejected: false.into(),
        revoked: Mutex::default(),
    });
    let pap = PapService::new(repo.clone())
        .with_credential_registration(gateway.clone())
        .with_scope_execution(gateway.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    let moved = pap.create_policy("A", &credential("one", 1000)).unwrap();
    let kept = pap.create_policy("B", &credential("two", 1000)).unwrap();
    pap.recover_scopes().unwrap();
    let original = pap.list_scopes(10, 0).unwrap().items.pop().unwrap();
    assert_eq!(original.policy_snapshots.len(), 2);
    pap.update_policy(&moved.policy_id, "A", &credential("one", 1001))
        .unwrap();
    gateway.rejected.store(true, Ordering::Relaxed);
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(repo.get_scope(&original.scope_id).unwrap(), original);
    assert_eq!(pap.list_scopes(10, 0).unwrap().total, 1);
    gateway.rejected.store(false, Ordering::Relaxed);
    pap.sweep_deleting_scopes().unwrap();
    let groups = pap.list_scopes(10, 0).unwrap().items;
    assert_eq!(groups.len(), 2);
    for group in &groups {
        assert_eq!(group.policy_snapshots.len(), 1);
        match group.owner_uid {
            Some(1000) => assert_eq!(group.policy_snapshots[0].policy_id, kept.policy_id),
            Some(1001) => assert_eq!(group.policy_snapshots[0].policy_id, moved.policy_id),
            actual => panic!("unexpected owner {actual:?}"),
        }
    }
    let stale_sources = vec![
        (moved.policy_id, moved.revision),
        (kept.policy_id, kept.revision),
    ];
    assert_eq!(
        repo.replace_automatic_scopes(
            &asc_pap::ScopePublication::from([(
                original.scope_id.clone(),
                asc_pap::ScopeUpdate {
                    expected: None,
                    candidate: Some(original.clone())
                }
            )]),
            &stale_sources
        ),
        Err(PapError::Conflict)
    );
}

#[test]
fn gateway_selects_each_grants_own_uid_and_keeps_cross_policy_http_restrictions() {
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let gateway = Arc::new(Gateway {
        repo: repo.clone(),
        rejected: false.into(),
        revoked: Mutex::default(),
    });
    let pap = PapService::new(repo)
        .with_credential_registration(gateway.clone())
        .with_scope_execution(gateway)
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    let PolicySource::Cedar(mut mixed) = credential("github", 1000) else {
        unreachable!()
    };
    let PolicySource::Cedar(gitlab) = credential("gitlab", 1000) else {
        unreachable!()
    };
    mixed.text.push_str(&gitlab.text.replace(
        " && principal has ownerUid && principal.ownerUid == 1000",
        "",
    ));
    let PolicySource::Cedar(root) = credential("root", 0) else {
        unreachable!()
    };
    mixed.text.push_str(&root.text);
    mixed.text.push_str(
        r#"
        forbid(principal is SecCore::Subject, action == SecCore::Action::"process.spawn", resource)
        when {principal has agentType && principal.agentType == "qoder"};"#,
    );
    let policy = pap
        .create_policy("mixed", &PolicySource::Cedar(mixed))
        .unwrap();
    pap.recover_scopes().unwrap();
    let groups = pap.list_scopes(10, 0).unwrap().items;
    assert_eq!(groups.len(), 1);
    assert_eq!(groups[0].owner_uid, Some(1000));
    let plan = asc_gateway_plan::compile_scope(&groups[0]).unwrap();
    assert_eq!(plan.rules.len(), 1);
    assert_eq!(plan.credentials[0].as_str(), "pair-github");
    let diagnostics = pap
        .policy_details(&policy.policy_id, policy.revision)
        .unwrap()
        .automatic_diagnostics;
    assert_eq!(
        diagnostics
            .iter()
            .filter(|d| d.state == "unassigned"
                && d.reason.as_deref().is_some_and(|m| m.contains("ownerUid")))
            .count(),
        2
    );

    let restriction = PolicySource::Cedar(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"forbid(principal, action == SecCore::Action::"network.send", resource is SecCore::HttpEndpoint)
            when {principal has agentType && principal.agentType == "qoder"};"#.into(),
    });
    let extra = pap.create_policy("http restriction", &restriction).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    // The fake publisher exposes PAP's candidate. The production HTTP compiler cannot
    // implement forbid yet, so it must reject this candidate before moving any traffic.
    let scope = pap.list_scopes(10, 0).unwrap().items.pop().unwrap();
    assert!(
        scope
            .policy_snapshots
            .iter()
            .any(|s| s.policy_id == extra.policy_id)
    );
    assert!(asc_gateway_plan::compile_scope(&scope).is_err());
}

#[test]
fn actplane_only_receives_the_file_statement_from_a_mixed_resource_membership_policy() {
    let pap = PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap()))
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    let PolicySource::Cedar(mut policy) = file("/work/A") else {
        unreachable!()
    };
    policy.text.push_str(r#"
        forbid(principal, action, resource in SecCore::HttpEndpoint::"remote")
        when { principal has agentType && principal.agentType == "qoder" };
        forbid(principal, action, resource is SecCore::HttpEndpoint in SecCore::HttpEndpoint::"other")
        when { principal has agentType && principal.agentType == "qoder" };"#);
    pap.create_policy("mixed", &PolicySource::Cedar(policy))
        .unwrap();
    pap.recover_scopes().unwrap();
    let scopes = pap.list_scopes(10, 0).unwrap().items;
    assert_eq!(scopes.len(), 1);
    let selected = scopes[0].policy_snapshots[0].deployment.as_ref().unwrap();
    assert_eq!(
        selected.backend,
        asc_policy_types::policy::DeploymentBackend::ActPlane
    );
    assert_eq!(selected.statement_ids, ["policy0".to_owned()].into());
}

#[test]
fn registering_only_gateway_does_not_derive_file_scopes() {
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = PapService::new(repo)
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            &[asc_gateway_plan::selection::SELECTOR],
            || {},
        );
    pap.create_policy("file", &file("/work/A")).unwrap();
    pap.recover_scopes().unwrap();
    assert_eq!(pap.list_scopes(10, 0).unwrap().total, 0);
}

#[test]
fn splitting_a_shared_scope_withdraws_the_old_grants_until_retry() {
    use std::sync::atomic::Ordering;
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let gateway = Arc::new(Gateway {
        repo: repo.clone(),
        rejected: false.into(),
        revoked: Mutex::default(),
    });
    let pap = PapService::new(repo.clone())
        .with_credential_registration(gateway.clone())
        .with_scope_execution(gateway.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    let a = pap.create_policy("A", &credential("one", 1000)).unwrap();
    let b = pap.create_policy("B", &credential("two", 1000)).unwrap();
    pap.recover_scopes().unwrap();
    let shared = pap.list_scopes(10, 0).unwrap().items.pop().unwrap();
    pap.update_policy(&a.policy_id, "A", &credential("one", 1001))
        .unwrap();
    pap.update_policy(&b.policy_id, "B", &credential("two", 1002))
        .unwrap();
    gateway.rejected.store(true, Ordering::Relaxed);
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(repo.get_scope(&shared.scope_id).unwrap(), shared);
    assert_eq!(
        *gateway.revoked.lock().unwrap(),
        vec![shared.scope_id.clone()]
    );
    gateway.rejected.store(false, Ordering::Relaxed);
    pap.sweep_deleting_scopes().unwrap();
    let active: BTreeMap<_, _> = pap
        .list_scopes(10, 0)
        .unwrap()
        .items
        .into_iter()
        .filter(|s| s.status == asc_policy_types::scope::ScopeStatus::Active)
        .map(|s| {
            (
                s.owner_uid.unwrap(),
                s.policy_snapshots[0].policy_id.clone(),
            )
        })
        .collect();
    assert_eq!(
        active,
        BTreeMap::from([(1001, a.policy_id), (1002, b.policy_id)])
    );
}

#[test]
fn retry_finishes_old_automatic_deletion_before_reusing_its_scope_id() {
    use asc_policy_repository::{BindingStateRepository, BindingStateWrite, WriteResult};
    use asc_policy_types::scope::ScopeStatus;

    let (pap, repo) = automatic_file_service();
    let old = pap.create_policy("old", &file("/work/A")).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let id = pap.list_scopes(1, 0).unwrap().items.remove(0).scope_id;
    let process = ProcessIdentity {
        boot_id: "boot".into(),
        pid_namespace: "pid:[1]".into(),
        pid: 31,
        start_time: 42,
    };
    let binding = repo
        .sync_observed_scope_instances(
            &id,
            std::slice::from_ref(&process),
            &BTreeMap::from([(process.clone(), 1000)]),
            repo.automatic_scope_generation(&id).unwrap(),
        )
        .unwrap()
        .remove(0)
        .binding
        .spec
        .binding_id;
    pap.delete_policy_revision(&old.policy_id, old.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let pending = repo.get_binding_state(&binding).unwrap().unwrap();
    assert_eq!(pending.binding.status.phase, BindingStatus::PendingDelete);
    assert!(
        repo.fail_pending_binding(&(&pending).into(), asc_pap::EnqueueError::Full)
            .unwrap()
    );
    let replacement = pap.create_policy("replacement", &file("/work/B")).unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(
        pap.get_binding(&binding).unwrap().status.phase,
        BindingStatus::DeleteFailed
    );

    let old_scope = pap.retry_scope(&id).unwrap();
    assert_eq!(old_scope.status, ScopeStatus::Deleting);
    assert_eq!(old_scope.policy_snapshots[0].policy_id, old.policy_id);
    let retried = repo.get_binding_state(&binding).unwrap().unwrap();
    assert_eq!(retried.binding.status.phase, BindingStatus::PendingDelete);
    pap.retry_scope(&id).unwrap();
    assert_eq!(repo.get_binding_state(&binding).unwrap().unwrap(), retried);

    // The worker acknowledges removal before the planner may reuse the deterministic ID.
    let mut deleting = retried.clone();
    deleting.binding.status = BindingStatus::Deleting.into();
    assert!(matches!(
        repo.compare_exchange_binding_state(&retried, &BindingStateWrite::new(deleting)),
        Ok(WriteResult::Applied(_))
    ));
    let deleting = repo.get_binding_state(&binding).unwrap().unwrap();
    assert!(matches!(
        repo.compare_exchange_binding_state(&deleting, &BindingStateWrite::delete()),
        Ok(WriteResult::Applied(_))
    ));
    assert_eq!(pap.get_scope(&id), Err(PapError::NotFound));
    pap.sweep_deleting_scopes().unwrap();
    let active = pap.get_scope(&id).unwrap();
    assert_eq!(active.status, ScopeStatus::Active);
    assert_eq!(active.policy_snapshots.len(), 1);
    assert_eq!(active.policy_snapshots[0].policy_id, replacement.policy_id);
    assert_eq!(pap.get_binding(&binding), Err(PapError::NotFound));
    assert_stale_deletion_leaves_replacement_untouched(&pap, &repo, &old_scope, &active, &process);
}

fn automatic_file_service() -> (
    PapService<SqlitePolicyRepository>,
    Arc<SqlitePolicyRepository>,
) {
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = PapService::new(repo.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            SELECTORS,
            || {},
        );
    (pap, repo)
}

fn assert_stale_deletion_leaves_replacement_untouched(
    pap: &PapService<SqlitePolicyRepository>,
    repo: &SqlitePolicyRepository,
    deleted: &PreparedScope,
    active: &PreparedScope,
    process: &ProcessIdentity,
) {
    use asc_policy_repository::BindingStateRepository;
    let id = &active.scope_id;
    let binding = repo
        .sync_observed_scope_instances(
            id,
            std::slice::from_ref(process),
            &BTreeMap::from([(process.clone(), 1000)]),
            repo.automatic_scope_generation(id).unwrap(),
        )
        .unwrap()
        .remove(0)
        .binding
        .spec
        .binding_id;
    let pending = repo.get_binding_state(&binding).unwrap().unwrap();
    assert!(
        repo.fail_pending_binding(&(&pending).into(), asc_pap::EnqueueError::Full)
            .unwrap()
    );
    let failed = repo.get_binding_state(&binding).unwrap().unwrap();
    assert_eq!(failed.binding.status.phase, BindingStatus::ApplyFailed);
    // Resume the operations after the same ID now names a different active assignment.
    assert_eq!(&pap.retry_scope_snapshot(deleted).unwrap(), deleted);
    assert!(pap.delete_scope_snapshot(deleted).unwrap().completed);
    assert_eq!(&pap.get_scope(id).unwrap(), active);
    assert_eq!(repo.get_binding_state(&binding).unwrap().unwrap(), failed);
}

#[test]
fn automatic_retry_pins_the_authorized_candidate_or_serving_snapshot() {
    let (pap, repo) = automatic_file_service();
    let original = pap
        .create_policy("original", &file("/work/original"))
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let old_active = pap.list_scopes(1, 0).unwrap().items.remove(0);
    let id = &old_active.scope_id;
    assert_eq!(
        PapService::new(repo).retry_scope(id),
        Err(PapError::Unavailable)
    );
    pap.delete_policy_revision(&original.policy_id, original.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(pap.get_scope(id), Err(PapError::NotFound));

    let replacement = pap
        .create_policy("replacement", &file("/work/one"))
        .unwrap();
    let unpublished = pap.scope_for_retry(id).unwrap();
    let second = pap
        .update_policy(&replacement.policy_id, "replacement", &file("/work/two"))
        .unwrap();
    assert_eq!(
        pap.retry_scope_snapshot(&unpublished),
        Err(PapError::Conflict)
    );
    assert_eq!(pap.get_scope(id), Err(PapError::NotFound));
    let serving = pap.retry_scope(id).unwrap();
    assert_eq!(serving.policy_snapshots[0].revision, second.revision);

    assert_eq!(
        pap.retry_scope_snapshot(&old_active),
        Err(PapError::Conflict)
    );
    assert_eq!(pap.get_scope(id).unwrap(), serving);
    let third = pap
        .update_policy(&replacement.policy_id, "replacement", &file("/work/three"))
        .unwrap();
    let applied = pap.retry_scope_snapshot(&serving).unwrap();
    assert_eq!(applied.policy_snapshots[0].revision, third.revision);
    assert_eq!(pap.get_scope(id).unwrap(), applied);
}

#[test]
fn selection_is_shared_per_consumer_and_bindings_pin_the_selected_fragment() {
    use asc_policy_cedar::{
        deployment::DeploymentSelector,
        selection::{SelectedStatement, Selection, ValidatedStatement},
    };
    use std::sync::atomic::{AtomicUsize, Ordering};

    static PASSES: [AtomicUsize; 3] = [const { AtomicUsize::new(0) }; 3];
    fn sandbox(input: &ValidatedStatement<'_>) -> Selection {
        PASSES[0].fetch_add(1, Ordering::SeqCst);
        input.selection(input.select_operations(&["write"]))
    }
    fn actplane(input: &ValidatedStatement<'_>) -> Selection {
        PASSES[1].fetch_add(1, Ordering::SeqCst);
        (SELECTORS[0].select)(input)
    }
    fn gateway(input: &ValidatedStatement<'_>) -> Selection {
        PASSES[2].fetch_add(1, Ordering::SeqCst);
        (SELECTORS[1].select)(input)
    }
    const COUNTED: &[DeploymentSelector] = &[
        DeploymentSelector {
            select: actplane,
            ..asc_policy_translator_agentsight::selection::SELECTOR
        },
        DeploymentSelector {
            select: gateway,
            ..asc_gateway_plan::selection::SELECTOR
        },
    ];
    let (pap, repo) = automatic_file_service();
    let pap = pap.with_automatic_scopes(
        Ok(BTreeMap::from([(
            "qoder".into(),
            ProcessMatcher::Name {
                process_name: "qoder".into(),
            },
        )])),
        COUNTED,
        || {},
    );
    let mut source = file("/work/reports");
    let PolicySource::Cedar(cedar) = &mut source else {
        unreachable!()
    };
    cedar.text =
        r#"forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
        when {principal has agentType && principal.agentType == "qoder"}
        when {resource.path == "/work/reports" || resource.path like "/work/reports/*"}
        when {context.input.operation == SecCore::WriteOperation::"write" ||
              context.input.operation == SecCore::WriteOperation::"delete" ||
              context.input.operation == SecCore::WriteOperation::"rename"};"#
            .into();
    let policy = pap.create_policy("reports", &source).unwrap();
    let requests = pap.clone();
    let first = requests.sandbox_selections(sandbox).unwrap();
    let (_, row) = first.iter().next().unwrap();
    let SelectedStatement::Fragment { cedar, .. } = &row.selected else {
        panic!("expected Sandbox fragment")
    };
    assert!(cedar.contains("write") && !cedar.contains("delete") && !cedar.contains("rename"));
    for _ in 0..1000 {
        assert!(Arc::ptr_eq(
            &first,
            &requests.sandbox_selections(sandbox).unwrap()
        ));
    }
    for _ in 0..3 {
        pap.sweep_deleting_scopes().unwrap();
    }
    let scopes = pap.list_scopes(10, 0).unwrap().items;
    assert_eq!(scopes.len(), 1);
    let scope = &scopes[0];
    let selected = scope.policy_snapshots[0].deployment.as_ref().unwrap();
    let fragment = selected.fragments.values().next().unwrap();
    assert!(
        fragment.contains("write") && fragment.contains("delete") && !fragment.contains("rename")
    );
    let instances: Vec<_> = (31..34)
        .map(|pid| ProcessIdentity {
            boot_id: "boot1".into(),
            pid_namespace: "pid:[1]".into(),
            pid,
            start_time: 42,
        })
        .collect();
    let bindings = repo
        .sync_observed_scope_instances(
            &scope.scope_id,
            &instances,
            &BTreeMap::new(),
            repo.automatic_scope_generation(&scope.scope_id).unwrap(),
        )
        .unwrap();
    assert_eq!(bindings.len(), 3);
    for binding in bindings {
        assert_eq!(
            binding.binding.spec.policy.deployment.as_ref(),
            Some(selected)
        );
    }
    assert_eq!(
        PASSES.each_ref().map(|n| n.load(Ordering::SeqCst)),
        [1, 1, 1]
    );
    let PolicySource::Cedar(cedar) = &mut source else {
        unreachable!()
    };
    cedar.text = cedar.text.replace("/work/reports", "/work/new");
    pap.update_policy(&policy.policy_id, "reports", &source)
        .unwrap();
    let next = requests.sandbox_selections(sandbox).unwrap();
    assert!(next.generation > first.generation);
    pap.retry_scope(&scope.scope_id).unwrap();
    assert_eq!(
        PASSES.each_ref().map(|n| n.load(Ordering::SeqCst)),
        [2, 2, 2]
    );
}

#[test]
fn a_mixed_policy_keeps_process_and_cgroup_rules_on_separate_targets() {
    use asc_policy_types::scope::ScopeSelector;
    let (pap, repo) = automatic_file_service();
    let PolicySource::Cedar(mut source) = file("/process-only") else {
        unreachable!()
    };
    source.schema = asc_policy_cedar::schema::embedded_reference();
    source.text.push_str(r#"
        forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.read", resource is SecCore::File)
        when {principal has cgroupId && principal.cgroupId == "42" && resource.path == "/host-only"};
        forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.write", resource is SecCore::File)
        when {principal has kubernetes && principal.kubernetes.containerName == "agent"
            && context.input.operation == SecCore::WriteOperation::"delete" && resource.path == "/pod-only"};"#);
    let policy = pap
        .create_policy("mixed", &PolicySource::Cedar(source.clone()))
        .unwrap();
    pap.recover_scopes().unwrap();
    let scopes = repo.list_scopes(10, 0).unwrap();
    assert_eq!(scopes.total, 2);
    for scope in scopes.items {
        let (expected, owner) = match scope.selector {
            ScopeSelector::Process { .. } => ("policy0", Some(1000)),
            ScopeSelector::CgroupId { cgroup_id: 42 } => ("policy1", None),
            _ => panic!("unexpected automatic target"),
        };
        assert_eq!(scope.owner_uid, owner);
        let selection = scope.policy_snapshots[0].deployment.as_ref().unwrap();
        assert_eq!(selection.statement_ids, [expected.to_owned()].into());
        let residual = asc_policy_cedar::deployment::selected_pst(&source, selection).unwrap();
        assert_eq!(residual.policies.len(), 1);
    }
    let diagnostics = pap
        .policy_details(&policy.policy_id, policy.revision)
        .unwrap()
        .automatic_diagnostics;
    assert!(diagnostics.iter().any(|row| row.state == "unassigned"
        && row.statement_ids.contains("policy2")
        && row.scope_id.is_none()));
    assert!(
        diagnostics
            .iter()
            .any(|row| row.state == "waitingForCgroup")
    );
}
