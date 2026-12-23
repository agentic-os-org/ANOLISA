//! One discovered cgroup can have several independently versioned bindings.
use super::*;
use asc_policy_types::authoring::PolicySource;
use asc_policy_types::cedar::CedarPolicySource;
use std::sync::Arc;

fn policy(sessions: &[Option<&str>]) -> PolicySource {
    let mut text = String::new();
    for (i, session) in sessions.iter().enumerate() {
        let condition = session.map_or_else(String::new, |s| {
            format!(r#" && principal has sessionId && principal.sessionId == "{s}""#)
        });
        let PolicySource::Cedar(rule) = cgroup_policy(&format!("{AGENT}{condition}")) else {
            unreachable!()
        };
        text.push_str(&rule.text.replace("/work/secret", &format!("/work/{i}")));
        text.push('\n');
    }
    PolicySource::Cedar(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text,
    })
}

fn binding(
    intents: &[BindingIntentReceipt],
    policy_id: &ResourceId,
    session: Option<&str>,
) -> ResourceId {
    intents
        .iter()
        .find(|intent| {
            &intent.spec.policy.policy_id == policy_id
                && intent.spec.scope.session_id.as_deref() == session
        })
        .unwrap()
        .spec
        .binding_id
        .clone()
}

#[test]
fn mixed_policy_groups_share_discovery_but_reconcile_independently_after_restart() {
    let dir = private_dir();
    let path = dir.path().join("policy-state.db");
    let db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let mixed = pap
        .create_policy("mixed", &policy(&[None, Some("A"), Some("A"), Some("B")]))
        .unwrap();
    let extra = pap.create_policy("extra", &policy(&[Some("A")])).unwrap();
    pap.recover_scopes().unwrap();
    let scopes = db.list_scopes(10, 0).unwrap();
    assert_eq!(scopes.total, 1);
    assert_eq!(scopes.items[0].policy_snapshots.len(), 2);
    let id = &scopes.items[0].scope_id;
    let instance = container_instance(POD_UID, 'a');
    let current = db
        .sync_cgroup_instance(id, Some(&instance), Some(1))
        .unwrap();
    assert_eq!(current.len(), 4);
    let all = binding(&current, &mixed.policy_id, None);
    let a = binding(&current, &mixed.policy_id, Some("A"));
    let b = binding(&current, &mixed.policy_id, Some("B"));
    let other = binding(&current, &extra.policy_id, Some("A"));
    for intent in &current {
        let selection = intent.spec.policy.deployment.as_ref().unwrap();
        let expected = if intent.spec.binding_id == a { 2 } else { 1 };
        assert_eq!(selection.statement_ids.len(), expected);
        assert_eq!(
            selection.single_session_id().unwrap(),
            intent.spec.scope.session_id.as_deref()
        );
    }
    mark_cgroup_installed(&db, &a);
    let installed = db.get_binding_snapshot(&a).unwrap();
    let independent = db.get_binding_snapshot(&other).unwrap();
    drop(pap);
    drop(db);

    let db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    pap.recover_scopes().unwrap();
    assert_eq!(db.get_binding_snapshot(&a).unwrap(), installed);
    assert!(
        db.sync_cgroup_instance(id, Some(&instance), Some(1))
            .unwrap()
            .is_empty()
    );
    let replacement = pap
        .update_policy(&mixed.policy_id, "mixed", &policy(&[None, Some("B")]))
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    // No new observation is required to withdraw A. Its previous target
    // remains available to cleanup, while the two surviving keys are fenced.
    let removed = db.get_binding_snapshot(&a).unwrap();
    assert_eq!(removed.binding.status.phase, BindingStatus::PendingDelete);
    assert_eq!(removed.binding.spec, installed.binding.spec);
    assert_eq!(removed.deployments, installed.deployments);
    assert!(db.sync_cgroup_instance(id, None, Some(1)).is_err());
    let updated = db
        .sync_cgroup_instance(id, Some(&instance), Some(2))
        .unwrap();
    assert_eq!(updated.len(), 2);
    assert_eq!(binding(&updated, &mixed.policy_id, None), all);
    assert_eq!(binding(&updated, &mixed.policy_id, Some("B")), b);
    for intent in updated {
        assert_eq!(intent.spec.binding_revision.get(), 2);
        assert_eq!(intent.spec.policy.revision, replacement.revision);
        assert_eq!(intent.status.phase, BindingStatus::PendingApply);
    }
    assert_eq!(db.get_binding_snapshot(&other).unwrap(), independent);
    assert_eq!(db.get_binding_snapshot(&a).unwrap(), removed);

    let turnover = db
        .sync_cgroup_instance(id, Some(&container_instance(POD_UID, 'b')), Some(2))
        .unwrap();
    let (old, new): (Vec<_>, Vec<_>) = turnover
        .into_iter()
        .partition(|intent| intent.status.phase == BindingStatus::PendingDelete);
    assert_eq!((old.len(), new.len()), (3, 3));
    assert_eq!(binding(&old, &mixed.policy_id, None), all);
    assert_eq!(binding(&old, &mixed.policy_id, Some("B")), b);
    assert_eq!(binding(&old, &extra.policy_id, Some("A")), other);
    assert_ne!(binding(&new, &mixed.policy_id, None), all);
    assert_ne!(binding(&new, &mixed.policy_id, Some("B")), b);
    assert_ne!(binding(&new, &extra.policy_id, Some("A")), other);
}

#[test]
fn returning_group_waits_for_cleanup_and_rejects_stale_apply() {
    let db = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    let both = policy(&[Some("A"), Some("B")]);
    let source = pap.create_policy("mixed", &both).unwrap();
    pap.recover_scopes().unwrap();
    let id = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
    let instance = container_instance(POD_UID, 'a');
    let observe = |generation| {
        db.sync_cgroup_instance(&id, Some(&instance), Some(generation))
            .unwrap()
    };
    let first = observe(1);
    let a = binding(&first, &source.policy_id, Some("A"));
    let b = binding(&first, &source.policy_id, Some("B"));
    let original = db.get_binding_snapshot(&a).unwrap();
    let applying = transition(db.as_ref(), &original, BindingStatus::Applying);
    pap.update_policy(&source.policy_id, "mixed", &policy(&[Some("B")]))
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let mut late = applying.clone();
    late.binding.status = BindingStatus::Ready.into();
    assert_eq!(
        db.compare_exchange_binding_state(&applying, &BindingStateWrite::new(late))
            .unwrap(),
        WriteResult::Conflict
    );
    let pending = db.get_binding_snapshot(&a).unwrap();
    assert_eq!(pending.binding.status.phase, BindingStatus::PendingDelete);
    db.fail_pending_binding(
        &BindingIntentReceipt::from(&pending),
        asc_pap::EnqueueError::Full,
    )
    .unwrap();
    assert_eq!(
        db.get_binding(&a).unwrap().status.phase,
        BindingStatus::DeleteFailed
    );
    pap.update_policy(&source.policy_id, "mixed", &both)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    let surviving = observe(3);
    assert_eq!(surviving.len(), 1);
    assert_eq!(surviving[0].spec.binding_id, b);
    let retry = db.retry_scope(&id).unwrap();
    assert_eq!(retry.len(), 1);
    assert_eq!(retry[0].spec.binding_id, a);
    assert_eq!(retry[0].status.phase, BindingStatus::PendingDelete);
    let deleting = transition(
        db.as_ref(),
        &db.get_binding_snapshot(&a).unwrap(),
        BindingStatus::Deleting,
    );
    assert!(observe(3).is_empty());
    db.compare_exchange_binding_state(&deleting, &BindingStateWrite::delete())
        .unwrap();
    let admitted = observe(3);
    assert_eq!(admitted.len(), 1);
    assert_ne!(binding(&admitted, &source.policy_id, Some("A")), a);
    assert_eq!(admitted[0].spec.binding_revision.get(), 1);
    assert_eq!(admitted[0].status.phase, BindingStatus::PendingApply);
}

#[test]
fn session_column_must_match_the_pinned_binding_on_open() {
    let dir = private_dir();
    let path = dir.path().join("policy-state.db");
    let db = Arc::new(SqlitePolicyRepository::open(&path).unwrap());
    let pap = cgroup_pap(&db, POD_UID);
    pap.create_policy("session", &policy(&[Some("A")])).unwrap();
    pap.recover_scopes().unwrap();
    let id = db.list_scopes(10, 0).unwrap().items.pop().unwrap().scope_id;
    db.sync_cgroup_instance(&id, Some(&container_instance(POD_UID, 'a')), Some(1))
        .unwrap();
    drop(pap);
    drop(db);
    let db = rusqlite::Connection::open(&path).unwrap();
    assert_eq!(
        db.execute(
            "UPDATE bindings SET session_id=NULL WHERE session_id='A'",
            []
        )
        .unwrap(),
        1
    );
    drop(db);
    assert!(matches!(
        SqlitePolicyRepository::open(&path),
        Err(asc_policy_repository_sqlite::RepositoryError::Storage(
            StoreError::Corrupt
        ))
    ));
}
