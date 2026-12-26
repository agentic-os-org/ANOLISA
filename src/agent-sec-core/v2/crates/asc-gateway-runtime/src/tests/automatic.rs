//! Exercise candidate publication against the real PAP, credential store and manifest.
use super::*;
use asc_pap::ScopeExecution as _;
use asc_policy_types::cedar::CedarPolicySource;
use asc_policy_types::policy::{CredentialBinding, DeploymentBackend, DeploymentSelection};

fn source(fixture: &Fixture, revision: u32, text: &str) -> PreparedPolicy {
    named_source(fixture, "qoder", revision, text)
}
fn named_source(fixture: &Fixture, id: &str, revision: u32, text: &str) -> PreparedPolicy {
    source_with_pair(fixture, id, revision, text, &fixture.pair_id())
}
fn source_with_pair(
    fixture: &Fixture,
    id: &str,
    revision: u32,
    text: &str,
    pair: &CredentialId,
) -> PreparedPolicy {
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: text.into(),
    };
    let registrations = asc_policy_cedar::http::registrations(&source).unwrap();
    let policy = PreparedPolicy {
        policy_id: ResourceId::new(id).unwrap(),
        policy_name: "Qoder".into(),
        revision: Revision::new(revision).unwrap(),
        template: PolicySource::Cedar(source),
        deployment: None,
        credential_bindings: registrations
            .into_iter()
            .map(|rule| CredentialBinding {
                rule_id: rule.rule_id,
                pair_id: pair.as_str().into(),
            })
            .collect(),
    };
    fixture.repository.put_policy(&policy).unwrap()
}

fn candidate(
    policy: &PreparedPolicy,
    scope_id: &str,
    uid: u32,
    statements: &[&str],
) -> PreparedScope {
    let mut selected = policy.clone();
    selected.deployment = Some(DeploymentSelection {
        session_ids: std::collections::BTreeMap::new(),
        skipped: Vec::new(),
        fragments: std::collections::BTreeMap::new(),
        backend: DeploymentBackend::Gateway,
        statement_ids: statements.iter().map(|id| (*id).to_owned()).collect(),
    });
    PreparedScope {
        scope_id: ResourceId::new(scope_id).unwrap(),
        selector: ScopeSelector::Process {
            matcher: ProcessMatcher::Name {
                process_name: "qoder".into(),
            },
        },
        owner_uid: Some(uid),
        policy_snapshots: vec![selected],
        status: ScopeStatus::Active,
    }
}

fn publish(
    service: &GatewayService,
    expected: Option<&PreparedScope>,
    candidate: &PreparedScope,
    others: &[(Option<&PreparedScope>, Option<&PreparedScope>)],
) -> Result<(), GatewayError> {
    let sources = service
        .repository
        .all_current_policies()
        .unwrap()
        .into_iter()
        .filter(asc_pap::is_automatic_source)
        .map(|p| (p.policy_id, p.revision))
        .collect::<Vec<_>>();
    let mut updates = asc_pap::ScopePublication::from([(
        candidate.scope_id.clone(),
        asc_pap::ScopeUpdate {
            expected: expected.cloned(),
            candidate: Some(candidate.clone()),
        },
    )]);
    for &(old, next) in others {
        let id = next.or(old).unwrap().scope_id.clone();
        assert!(
            updates
                .insert(
                    id,
                    asc_pap::ScopeUpdate {
                        expected: old.cloned(),
                        candidate: next.cloned()
                    }
                )
                .is_none()
        );
    }
    service.publish_candidate(&updates, &sources)
}

// Inspect the actual file named by the manifest that the proxy acknowledged.
fn published(fixture: &Fixture) -> Vec<asc_gateway_plan::Plan> {
    let dir = &fixture.config.runtime_dir;
    let manifest: serde_json::Value =
        serde_json::from_slice(&fs::read(dir.join("active.json")).unwrap()).unwrap();
    manifest["listeners"]
        .as_array()
        .unwrap()
        .iter()
        .map(|listener| {
            serde_json::from_slice(&fs::read(dir.join(listener["plan"].as_str().unwrap())).unwrap())
                .unwrap()
        })
        .collect()
}

const QODER: &str = include_str!("../../../../fixtures/policy/qoder-v3.cedar");

#[test]
fn pap_size_and_scope_limits_reject_candidates_before_changing_the_live_gateway() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let pair = fixture.pair_id();
    let service = fixture.service();
    let serving = grant_for(&fixture, "original", 1, UID, &pair, "serving");
    publish(&service, None, &serving, &[]).unwrap();
    service.enable().unwrap();
    ready_binding(
        &fixture,
        &GatewayBindingClient::new(service.clone()),
        &serving,
        77,
        &[],
    );
    let current_rules = fixture.rules();
    assert!(current_rules.contains("counter redirect"));
    let current_manifest = fs::read(fixture.config.runtime_dir.join("active.json")).unwrap();
    let check_rejected = |next: &PreparedScope, reason: &str| {
        assert!(
            publish(&service, None, next, &[])
                .unwrap_err()
                .to_string()
                .contains(reason)
        );
        assert!(fixture.host.log().active);
        assert_eq!(fixture.rules(), current_rules);
        assert_eq!(
            fs::read(fixture.config.runtime_dir.join("active.json")).unwrap(),
            current_manifest
        );
        assert!(matches!(
            fixture.repository.get_scope(&next.scope_id),
            Err(asc_pap::PapError::NotFound)
        ));
    };
    let mut too_big = grant_for(&fixture, "large-first", 1, UID, &pair, "too-big");
    for i in 0..5 {
        let name = format!("large-{i}");
        let padded = QODER.replace("api.github.com", &format!("{name}.example.com"))
            + "\n//"
            + &"x".repeat(210 * 1024);
        let snapshot = named_source(&fixture, &name, 1, &padded);
        too_big
            .policy_snapshots
            .extend(candidate(&snapshot, "too-big", UID, &["policy1"]).policy_snapshots);
    }
    assert!(serde_json::to_vec(&too_big).unwrap().len() > 1024 * 1024);
    check_rejected(&too_big, "exceeds 1 MiB");

    let manual = fixture.scope("manual-seed", 1);
    for i in 0..30 {
        let mut scope = manual.clone();
        scope.scope_id = ResourceId::new(format!("manual-{i}")).unwrap();
        fixture.repository.put_scope(&scope).unwrap();
    }
    let overflow = grant_for(&fixture, "overflow", 1, UID, &pair, "overflow");
    check_rejected(&overflow, "32 active Scopes");
}

fn automatic_gateway_pap(
    fixture: &Fixture,
    service: Arc<GatewayService>,
) -> asc_pap::PapService<SqlitePolicyRepository> {
    asc_pap::PapService::new(fixture.repository.clone())
        .with_scope_execution(service)
        .with_scope_discovery(Arc::new(DiscoveryRecorder::default()))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            &[asc_gateway_plan::selection::SELECTOR],
            || {},
        )
}

#[test]
fn rejected_current_revision_fences_the_old_gateway_until_valid_publication() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let get = QODER.replace("== 1000", &format!("== {UID}"));
    let pap = automatic_gateway_pap(&fixture, service.clone());
    source(&fixture, 1, &get);
    pap.recover_scopes().unwrap();
    let first = fixture
        .repository
        .list_scopes(1, 0)
        .unwrap()
        .items
        .remove(0);
    service.enable().unwrap();
    let client = GatewayBindingClient::new(service.clone());
    ready_binding(&fixture, &client, &first, 77, &[]);
    let serving = published(&fixture);
    assert!(matches!(
        service.status(UID).scopes[0].automatic,
        Some(crate::AutomaticPublication::Serving {
            can_inject: true,
            ..
        })
    ));
    assert_eq!(
        serving[0].rules[0].matcher.methods,
        [asc_gateway_plan::Method::Get]
    );
    let denied = format!(
        "{get}\nforbid(principal,action,resource is SecCore::HttpEndpoint) when {{ resource.host == \"api.github.com\" }};"
    );
    let invalid = candidate(
        &source(&fixture, 2, &denied),
        first.scope_id.as_str(),
        UID,
        &["policy1", "policy2"],
    );
    ready_binding(&fixture, &client, &first, 78, &[77]);
    pap.sweep_deleting_scopes().unwrap();
    assert!(published(&fixture).is_empty());
    assert_eq!(fixture.rules().matches("counter redirect").count(), 0);
    assert_eq!(
        fixture.repository.get_scope(&first.scope_id).unwrap(),
        first
    );
    drop(pap);
    drop(client);
    drop(service);
    let restarted = fixture.service();
    restarted.recover().unwrap();
    assert!(published(&fixture).is_empty());
    assert_eq!(
        restarted.status(UID).scopes[0].automatic,
        Some(crate::AutomaticPublication::Unavailable)
    );
    assert_eq!(fixture.rules().matches("counter redirect").count(), 0);
    assert!(publish(&restarted, Some(&first), &invalid, &[]).is_err());
    assert!(published(&fixture).is_empty());
    let post = get.replace(
        "context.input.method == \"GET\"",
        "[\"GET\", \"OPTIONS\", \"POST\"].contains(context.input.method)",
    );
    let corrected = candidate(
        &source(&fixture, 3, &post),
        first.scope_id.as_str(),
        UID,
        &["policy1"],
    );
    publish(&restarted, Some(&first), &corrected, &[]).unwrap();
    assert_eq!(
        published(&fixture)[0].rules[0].matcher.methods,
        [
            asc_gateway_plan::Method::Get,
            asc_gateway_plan::Method::Post
        ]
    );
    assert_eq!(fixture.rules().matches("counter redirect").count(), 0);
    // 78 execed into another executable while the daemon was offline. Its pidfd,
    // cgroup and UID still match, but discovery now selects only the original 77.
    let generation = fixture
        .repository
        .automatic_scope_generation(&first.scope_id)
        .unwrap()
        .unwrap();
    assert!(
        restarted
            .resume_observed(&first.scope_id, generation + 1, &[process(78)])
            .is_err()
    );
    assert_eq!(fixture.rules().matches("counter redirect").count(), 0);
    restarted
        .resume_observed(&first.scope_id, generation, &[process(77)])
        .unwrap();
    assert_eq!(fixture.rules().matches("counter redirect").count(), 1);
    assert!(fixture.rules().contains("-77-"));
    assert!(!fixture.rules().contains("-78-"));
    assert!(publish(&restarted, Some(&first), &invalid, &[]).is_err());
    assert_eq!(
        fixture.repository.get_scope(&first.scope_id).unwrap(),
        corrected
    );
}

#[test]
fn cached_noop_publication_with_stale_sources_withdraws_the_obsolete_listener() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let scope = grant_for(&fixture, "grant", 1, UID, &fixture.pair_id(), "auto");
    publish(&service, None, &scope, &[]).unwrap();
    service.enable().unwrap();
    ready_binding(
        &fixture,
        &GatewayBindingClient::new(service.clone()),
        &scope,
        77,
        &[],
    );
    assert_eq!(published(&fixture).len(), 1);

    let original = fixture.repository.automatic_source_revisions().unwrap();
    grant_for(&fixture, "grant", 2, UID, &fixture.pair_id(), "auto");
    let updates = asc_pap::ScopePublication::from([(
        scope.scope_id.clone(),
        asc_pap::ScopeUpdate {
            expected: Some(scope.clone()),
            candidate: Some(scope),
        },
    )]);
    assert!(service.publish_candidate(&updates, &original).is_err());
    assert!(published(&fixture).is_empty());
    assert_eq!(fixture.rules().matches("counter redirect").count(), 0);
}

#[test]
fn recovered_listener_reports_only_routed_bindings() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let scope = grant_for(&fixture, "grant", 1, UID, &fixture.pair_id(), "auto");
    let service = fixture.service();
    publish(&service, None, &scope, &[]).unwrap();
    service.enable().unwrap();
    let client = GatewayBindingClient::new(service.clone());
    let first = ready_binding(&fixture, &client, &scope, 77, &[]).binding_id;
    let second = ready_binding(&fixture, &client, &scope, 78, &[77]).binding_id;
    let routes = |service: &GatewayService| {
        let scope = service.status(UID).scopes.remove(0);
        assert!(scope.bindings.contains(&first));
        assert!(scope.bindings.contains(&second));
        let Some(crate::AutomaticPublication::Serving {
            routed_bindings, ..
        }) = scope.automatic
        else {
            panic!("expected an acknowledged listener");
        };
        routed_bindings
    };
    assert_eq!(routes(&service).len(), 2);
    drop(client);
    drop(service);
    let restarted = fixture.service();
    restarted.recover().unwrap();
    publish(&restarted, Some(&scope), &scope, &[]).unwrap();
    assert!(routes(&restarted).is_empty());
    let generation = fixture
        .repository
        .automatic_scope_generation(&scope.scope_id)
        .unwrap()
        .unwrap();
    restarted
        .resume_observed(&scope.scope_id, generation, &[process(77)])
        .unwrap();
    assert_eq!(routes(&restarted).as_slice(), std::slice::from_ref(&first));
    let root = fixture.host.log().processes[&77].cgroup.clone();
    fixture
        .host
        .log()
        .processes
        .insert(90, foreign_member(root, 0));
    restarted.prepare_scope(&scope).unwrap();
    assert_eq!(fixture.rules().matches("counter redirect").count(), 0);
    assert!(routes(&restarted).is_empty());
}

#[test]
fn moving_a_grant_between_owners_preserves_the_credential_and_removes_the_old_listener() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let first = candidate(
        &source(&fixture, 1, &QODER.replace("== 1000", &format!("== {UID}"))),
        "qoder-first",
        UID,
        &["policy1"],
    );
    publish(&service, None, &first, &[]).unwrap();
    service.enable().unwrap();
    let moved = candidate(
        &source(
            &fixture,
            2,
            &QODER.replace("== 1000", &format!("== {}", UID + 1)),
        ),
        "qoder-next",
        UID + 1,
        &["policy1"],
    );
    publish(&service, None, &moved, &[(Some(&first), None)]).unwrap();
    let plans = published(&fixture);
    assert_eq!(plans.len(), 1);
    assert_eq!(plans[0].scope_id.as_str(), moved.scope_id.as_str());
    assert_eq!(plans[0].credentials, vec![fixture.pair_id()]);
    assert_eq!(
        fixture
            .repository
            .get_scope(&first.scope_id)
            .unwrap()
            .status,
        ScopeStatus::Deleting
    );
    assert_eq!(
        fixture.repository.get_scope(&moved.scope_id).unwrap(),
        moved
    );
}

#[test]
fn transferring_one_policy_preserves_the_other_grant_in_a_shared_listener() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let a = named_source(
        &fixture,
        "a",
        1,
        &QODER.replace("== 1000", &format!("== {UID}")),
    );
    let b = named_source(
        &fixture,
        "b",
        1,
        &QODER
            .replace("api.github.com", "storage.example.com")
            .replace("== 1000", &format!("== {UID}")),
    );
    let remaining = candidate(&b, "shared", UID, &["policy1"]);
    let mut shared = candidate(&a, "shared", UID, &["policy1"]);
    shared
        .policy_snapshots
        .extend_from_slice(&remaining.policy_snapshots);
    publish(&service, None, &shared, &[]).unwrap();
    service.enable().unwrap();
    let moved = candidate(
        &named_source(
            &fixture,
            "a",
            2,
            &QODER.replace("== 1000", &format!("== {}", UID + 1)),
        ),
        "new-owner",
        UID + 1,
        &["policy1"],
    );
    publish(&service, None, &moved, &[(Some(&shared), Some(&remaining))]).unwrap();
    let plans = published(&fixture);
    assert_eq!(plans.len(), 2);
    for (scope, expected_host) in [
        (&remaining, "storage.example.com"),
        (&moved, "api.github.com"),
    ] {
        let plan = plans
            .iter()
            .find(|plan| plan.scope_id.as_str() == scope.scope_id.as_str())
            .unwrap();
        assert_eq!(plan.rules.len(), 1);
        assert_eq!(plan.rules[0].matcher.host, expected_host);
        assert_eq!(plan.credentials, vec![fixture.pair_id()]);
        assert_eq!(
            &fixture.repository.get_scope(&scope.scope_id).unwrap(),
            scope
        );
    }
}

// Create independent registered pairs so retiring either one is observable.
fn second_pair(fixture: &Fixture) -> CredentialId {
    CredentialStore::open(&fixture.config.store_dir)
        .unwrap()
        .register_pairs(vec![PairInput {
            real: Secret::new(OTHER_REAL.to_owned()).unwrap(),
            fake: "Y".repeat(40),
        }])
        .unwrap()
        .remove(0)
}

fn grant_for(
    fixture: &Fixture,
    name: &str,
    rev: u32,
    uid: u32,
    pair: &CredentialId,
    scope_id: &str,
) -> PreparedScope {
    let cedar = QODER
        .replace("api.github.com", &format!("{name}.example.com"))
        .replace("qoder-github", name)
        .replace("== 1000", &format!("== {uid}"));
    candidate(
        &source_with_pair(fixture, name, rev, &cedar, pair),
        scope_id,
        uid,
        &["policy1"],
    )
}

#[test]
fn detach_retries_empty_scope_cleanup_before_forgetting_the_binding() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let scope = grant_for(&fixture, "grant", 1, UID, &fixture.pair_id(), "auto");
    publish(&service, None, &scope, &[]).unwrap();
    service.enable().unwrap();
    let client = GatewayBindingClient::new(service.clone());
    let binding = fixture.instance(&scope, 77, &[]).remove(0);
    let prepared = Fixture::prepared(&client, &binding);
    assert!(client.create(&prepared).error.is_none());
    fixture.transition(&binding, BindingStatus::Ready);
    fixture.transition(&binding, BindingStatus::Deleting);
    let process = fixture.host.log().processes.remove(&77).unwrap();
    let unit = process.cgroup.rsplit('/').next().unwrap();
    let target = [prepared.target];
    let saved = || {
        crate::state::State::load(&fixture.config.state_dir, &fixture.config.ports)
            .unwrap()
            .scopes
            .values()
            .any(|domain| domain.bindings.contains_key(&binding.binding_id))
    };
    assert!(saved());
    assert!(service.lock().pins.contains_key(&binding.binding_id));

    fixture.host.log().failed_operation = Some("remove scope");
    assert!(client.delete(&target).error.unwrap().is_recoverable());
    assert_eq!(fixture.host.log().scope_removals, [unit]);
    assert!(saved(), "failed cleanup must retain the persisted binding");
    assert!(service.lock().pins.contains_key(&binding.binding_id));
    assert!(
        service.status(UID).scopes[0]
            .bindings
            .contains(&binding.binding_id)
    );
    assert_eq!(fixture.rules(), crate::nft::render_delete());

    fixture.host.log().failed_operation = None;
    assert!(client.delete(&target).error.is_none());
    assert!(!saved());
    assert!(!service.lock().pins.contains_key(&binding.binding_id));
    assert!(client.delete(&target).error.is_none());
    assert_eq!(fixture.host.log().scope_removals, [unit, unit]);
}

#[test]
fn detach_retries_if_pap_retires_a_scope_during_routing() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let scope = grant_for(&fixture, "grant", 1, UID, &fixture.pair_id(), "auto");
    publish(&service, None, &scope, &[]).unwrap();
    service.enable().unwrap();
    let client = GatewayBindingClient::new(service.clone());
    let binding = fixture.instance(&scope, 77, &[]).remove(0);
    let prepared = Fixture::prepared(&client, &binding);
    assert!(client.create(&prepared).error.is_none());
    fixture.transition(&binding, BindingStatus::Ready);
    ready_binding(&fixture, &client, &scope, 88, &[77]);
    fixture.transition(&binding, BindingStatus::Deleting);

    let policy = &scope.policy_snapshots[0];
    fixture
        .repository
        .delete_policy_revision(&policy.policy_id, policy.revision)
        .unwrap();
    let repository = fixture.repository.clone();
    let retiring = scope.clone();
    fixture.host.log().on_route = Some(Box::new(move |_| {
        repository.delete_automatic_scope(&retiring, &[]).unwrap();
    }));
    let target = [prepared.target];
    assert!(client.delete(&target).error.unwrap().is_recoverable());
    assert_eq!(fixture.rules(), crate::nft::render_delete());
    assert!(
        service.status(UID).scopes[0]
            .bindings
            .contains(&binding.binding_id)
    );

    let deleting = fixture.repository.get_scope(&scope.scope_id).unwrap();
    assert_eq!(deleting.status, ScopeStatus::Deleting);
    service.revoke_scope(&deleting).unwrap();
    assert!(client.delete(&target).error.is_none());
    assert!(
        !service.status(UID).scopes[0]
            .bindings
            .contains(&binding.binding_id)
    );
}

#[test]
fn replacing_a_shared_grant_retries_until_the_old_attachment_detaches() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let pair = fixture.pair_id();
    let service = fixture.service();
    let client = GatewayBindingClient::new(service.clone());
    let mut shared = grant_for(&fixture, "a", 1, UID, &pair, "shared");
    shared
        .policy_snapshots
        .extend(grant_for(&fixture, "b", 1, UID, &pair, "shared").policy_snapshots);
    publish(&service, None, &shared, &[]).unwrap();
    service.enable().unwrap();
    let mut old_target = None;
    for binding in fixture.instance(&shared, 77, &[]) {
        let prepared = Fixture::prepared(&client, &binding);
        assert!(client.create(&prepared).error.is_none());
        fixture.transition(&binding, BindingStatus::Ready);
        if binding.policy.policy_id.as_str() == "a" {
            old_target = Some(prepared.target);
        }
    }
    let mut with_c = shared.clone();
    with_c
        .policy_snapshots
        .extend(grant_for(&fixture, "c", 1, UID, &pair, "shared").policy_snapshots);
    publish(&service, Some(&shared), &with_c, &[]).unwrap();
    let c = fixture.instance(&with_c, 77, &[]).remove(0);
    assert_eq!(c.policy.policy_id.as_str(), "c");
    let prepared = Fixture::prepared(&client, &c);
    let mut next = with_c.clone();
    let removed = next.policy_snapshots.remove(0);
    fixture
        .repository
        .delete_policy_revision(&removed.policy_id, removed.revision)
        .unwrap();
    publish(&service, Some(&with_c), &next, &[]).unwrap();

    let retry = || {
        let error = client.create(&prepared).error.unwrap();
        assert_eq!(error.kind, FailureKind::Retryable);
        assert_eq!(error.code, "GATEWAY_NOT_READY");
        assert_eq!(fixture.host.log().moves, [77]);
        assert_eq!(fixture.rules().matches("counter redirect").count(), 1);
    };
    retry();
    let pid = process(77);
    let changes = fixture
        .repository
        .sync_observed_scope_instances(
            &next.scope_id,
            std::slice::from_ref(&pid),
            &BTreeMap::from([(pid.clone(), UID)]),
            fixture
                .repository
                .automatic_scope_generation(&next.scope_id)
                .unwrap(),
        )
        .unwrap();
    assert_eq!(changes.len(), 1);
    assert_eq!(changes[0].spec.policy.policy_id, removed.policy_id);
    retry();
    assert!(client.delete(&[old_target.unwrap()]).error.is_none());
    assert!(client.create(&prepared).error.is_none());
    assert_eq!(fixture.host.log().moves, [77]);
    assert_eq!(fixture.rules().matches("counter redirect").count(), 1);
}

#[test]
fn shared_attachment_revision_advances_before_or_during_another_apply() {
    for during_validation in [false, true] {
        let fixture = Arc::new(Fixture::new());
        fixture.key(REAL);
        let pair = fixture.pair_id();
        let service = fixture.service();
        let client = GatewayBindingClient::new(service.clone());
        let b1 = grant_for(&fixture, "b", 1, UID, &pair, "shared");
        publish(&service, None, &b1, &[]).unwrap();
        service.enable().unwrap();
        let b = ready_binding(&fixture, &client, &b1, 77, &[]);
        let mut shared = b1.clone();
        shared
            .policy_snapshots
            .extend(grant_for(&fixture, "c", 1, UID, &pair, "shared").policy_snapshots);
        publish(&service, Some(&b1), &shared, &[]).unwrap();
        let c = fixture.instance(&shared, 77, &[]).remove(0);
        assert_eq!(c.policy.policy_id.as_str(), "c");
        let c_apply = Fixture::prepared(&client, &c);

        let PolicySource::Cedar(source) = &b.policy.template else {
            unreachable!()
        };
        let b2 = named_source(
            &fixture,
            "b",
            2,
            &source.text.replace("b.example.com", "new.example.com"),
        );
        let mut next = candidate(&b2, "shared", UID, &["policy1"]);
        next.policy_snapshots.push(c.policy.clone());
        publish(&service, Some(&shared), &next, &[]).unwrap();
        let owner = fixture.clone();
        let refresh = move || {
            let pid = process(77);
            let changes = owner
                .repository
                .sync_observed_scope_instances(
                    &next.scope_id,
                    std::slice::from_ref(&pid),
                    &BTreeMap::from([(pid.clone(), UID)]),
                    owner
                        .repository
                        .automatic_scope_generation(&next.scope_id)
                        .unwrap(),
                )
                .unwrap();
            assert_eq!(changes.len(), 1);
            assert_eq!(changes[0].spec.policy, next.policy_snapshots[0]);
            if during_validation {
                // A worker may claim B's new revision while C holds the Gateway lock.
                owner.transition(&changes[0].spec, BindingStatus::Applying);
            }
        };
        if during_validation {
            let path = fixture.host.log().processes[&77].cgroup.clone();
            fixture.host.log().on_scope_read = Some((
                path,
                Box::new(move |_| {
                    refresh();
                    Ok(())
                }),
            ));
        } else {
            refresh();
        }
        let error = client.create(&c_apply).error.unwrap();
        assert_eq!(error.kind, FailureKind::Retryable);
        assert_eq!(error.code, "GATEWAY_NOT_READY");
        assert!(fixture.host.log().on_scope_read.is_none());
        assert!(
            !service.status(UID).scopes[0]
                .bindings
                .contains(&c.binding_id)
        );

        let current = fixture.repository.get_binding(&b.binding_id).unwrap();
        assert_eq!(current.spec.policy.revision.get(), 2);
        if !during_validation {
            assert_eq!(current.status.phase, BindingStatus::PendingApply);
            fixture.transition(&current.spec, BindingStatus::Applying);
        }
        assert!(
            client
                .create(&Fixture::prepared(&client, &current.spec))
                .error
                .is_none()
        );
        fixture.transition(&current.spec, BindingStatus::Ready);
        assert!(client.create(&c_apply).error.is_none());
        assert_eq!(fixture.host.log().moves, [77]);
        assert_eq!(fixture.rules().matches("counter redirect").count(), 1);
    }
}

fn shared_revision(fixture: &Fixture, revision: u32) -> PreparedScope {
    let [mut shared, other] = ["a", "b"].map(|name| {
        let text = QODER
            .replace("qoder-github", name)
            .replace("== 1000", &format!("== {UID}"))
            .replace("api.github.com", &format!("{name}-{revision}.example.com"));
        candidate(
            &named_source(fixture, name, revision, &text),
            "shared",
            UID,
            &["policy1"],
        )
    });
    shared.policy_snapshots.extend(other.policy_snapshots);
    shared
}

fn discover_shared(
    fixture: &Fixture,
    scope: &PreparedScope,
) -> Vec<asc_policy_repository::BindingIntentReceipt> {
    let pid = process(77);
    fixture
        .repository
        .sync_observed_scope_instances(
            &scope.scope_id,
            std::slice::from_ref(&pid),
            &BTreeMap::from([(pid.clone(), UID)]),
            fixture
                .repository
                .automatic_scope_generation(&scope.scope_id)
                .unwrap(),
        )
        .unwrap()
}

fn gateway_worker(
    fixture: &Fixture,
    service: Arc<GatewayService>,
    clock: Arc<TestClock>,
) -> asc_pcp::BindingReconciler {
    use asc_policy_types::target::TranslationOutcome;
    asc_pcp::BindingReconciler::new(
        fixture.repository.clone(),
        Arc::new(|b: &PreparedBinding| Ok(TranslationOutcome::Translated(Fixture::target_plan(b)))),
        BTreeMap::from([(
            "gateway".into(),
            factory(Arc::new(GatewayBindingClient::new(service))),
        )]),
        "gateway".into(),
        clock,
        asc_pcp::RetryPolicy {
            max_attempts: 2,
            base_delay_ms: 1,
            max_delay_ms: 1,
        },
    )
    .unwrap()
}

fn assert_historical_ownership(
    fixture: &Fixture,
    service: &GatewayService,
    scope: &PreparedScope,
    id: &ResourceId,
) {
    use asc_pcp::Presence;
    let mut saved = fixture.repository.get_binding_snapshot(id).unwrap();
    assert_eq!(saved.binding.status.phase, BindingStatus::PendingApply);
    assert_eq!(saved.deployments[0].revision.get(), 1);
    assert_eq!(saved.deployments[0].last_confirmed, Some(Presence::Present));
    let inner = service.lock();
    let attachment = &inner.state.scopes[&ScopeId::new("shared").unwrap()].bindings[id];
    let owns = |state: &_| {
        GatewayService::attachment_eligible(
            state,
            scope,
            attachment,
            crate::binding::AttachmentUse::OwnCgroup,
        )
        .unwrap()
    };
    saved.deployments[0].presence = Presence::Unknown;
    assert!(owns(&saved));
    saved.deployments[0].last_confirmed = None;
    assert!(!owns(&saved));
    saved.deployments[0].last_confirmed = Some(Presence::Present);
    saved.deployments[0].target.cleanup.clear();
    assert!(!owns(&saved));
}

fn serving_bindings(service: &GatewayService) -> BTreeSet<ResourceId> {
    let scope = service.status(UID).scopes.remove(0);
    let Some(crate::AutomaticPublication::Serving {
        routed_bindings, ..
    }) = scope.automatic
    else {
        panic!("expected an acknowledged listener");
    };
    routed_bindings.into_iter().collect()
}

#[test]
fn serial_workers_update_two_confirmed_shared_attachments_even_after_restart() {
    use asc_pcp::{AttemptSchedule, Disposition};
    for (restart, fail_once) in [(false, false), (true, false), (false, true)] {
        let fixture = Fixture::new();
        fixture.key(REAL);
        let mut service = fixture.service();
        let first = shared_revision(&fixture, 1);
        publish(&service, None, &first, &[]).unwrap();
        service.enable().unwrap();
        fixture.host.log().processes.insert(77, TestProcess::new(0));
        let clock = Arc::new(TestClock::default());
        let first_worker = gateway_worker(&fixture, service.clone(), clock.clone());
        for receipt in discover_shared(&fixture, &first) {
            assert_eq!(
                first_worker
                    .reconcile(&receipt.spec.binding_id, &mut AttemptSchedule::default())
                    .unwrap(),
                Disposition::Completed
            );
        }
        drop(first_worker);
        let next = shared_revision(&fixture, 2);
        publish(&service, Some(&first), &next, &[]).unwrap();
        let [a, b] = discover_shared(&fixture, &next).try_into().unwrap();
        let [a, b] =
            [a, b].map(|r: asc_policy_repository::BindingIntentReceipt| r.binding.spec.binding_id);
        for id in [&a, &b] {
            assert_historical_ownership(&fixture, &service, &next, id);
        }
        if restart {
            drop(service);
            service = fixture.service();
            service.recover().unwrap();
            publish(&service, Some(&next), &next, &[]).unwrap();
            let generation = fixture
                .repository
                .automatic_scope_generation(&next.scope_id)
                .unwrap()
                .unwrap();
            service
                .resume_observed(&next.scope_id, generation, &[process(77)])
                .unwrap();
        } else {
            service.prepare_scope(&next).unwrap();
        }
        assert_eq!(service.lock().pins.len(), 2);
        assert!(serving_bindings(&service).is_empty());
        assert!(!fixture.rules().contains("counter redirect"));
        let worker = gateway_worker(&fixture, service.clone(), clock.clone());
        let mut a_schedule = AttemptSchedule::default();
        if fail_once {
            fixture.host.log().failed_operation = Some("next route install");
            let Disposition::RetryAt { at } = worker.reconcile(&a, &mut a_schedule).unwrap() else {
                panic!("expected a scheduled retry after the nft install failed");
            };
            assert!(fixture.host.log().failed_operation.is_none());
            assert!(!service.lock().pins.contains_key(&a));
            assert!(serving_bindings(&service).is_empty());
            clock.0.store(at, Ordering::Relaxed);
        }
        assert_eq!(
            worker
                .reconcile(&b, &mut AttemptSchedule::default())
                .unwrap(),
            Disposition::Completed
        );
        assert_eq!(serving_bindings(&service), BTreeSet::from([b.clone()]));
        if fail_once {
            assert!(!service.lock().pins.contains_key(&a));
        }
        assert_eq!(
            worker.reconcile(&a, &mut a_schedule).unwrap(),
            Disposition::Completed
        );
        assert_eq!(
            serving_bindings(&service),
            BTreeSet::from([a.clone(), b.clone()])
        );
        for id in [a, b] {
            assert_eq!(
                fixture.repository.get_binding(&id).unwrap().status.phase,
                BindingStatus::Ready
            );
        }
        assert_eq!(fixture.host.log().moves, [77]);
        assert_eq!(fixture.rules().matches("counter redirect").count(), 1);
    }
}

#[test]
fn live_process_rebinds_after_automatic_route_and_binding_are_withdrawn() {
    check_released_cgroup_recovery(ReclaimCase::Stable);
}

#[test]
fn automatic_reclaim_recovers_when_children_fork_during_gather_or_final_verification() {
    for skip_first_read in [false, true] {
        check_released_cgroup_recovery(ReclaimCase::Fork { skip_first_read });
    }
}

#[test]
fn automatic_reclaim_retries_when_forks_exhaust_resampling() {
    check_released_cgroup_recovery(ReclaimCase::Churn);
}

#[test]
fn automatic_reclaim_retries_when_a_live_descendant_is_omitted_from_the_tree() {
    check_released_cgroup_recovery(ReclaimCase::Omission);
}

#[test]
fn automatic_reclaim_rejects_nested_foreign_members_during_gather_or_final_verification() {
    for skip_first_read in [false, true] {
        check_released_cgroup_recovery(ReclaimCase::Foreign { skip_first_read });
    }
}

#[test]
fn automatic_reclaim_recovers_a_valid_tree_after_a_post_rename_failure_and_other_detach() {
    check_released_cgroup_save_failure(false);
}

#[test]
fn automatic_reclaim_rechecks_members_after_a_post_rename_failure_and_other_detach() {
    check_released_cgroup_save_failure(true);
}

fn check_released_cgroup_save_failure(reparent_child: bool) {
    use asc_pcp::{AttemptSchedule, Disposition};

    let ReleasedGateway {
        fixture,
        service,
        restored,
        original_cgroup,
        recovered,
        fresh,
    } = prepare_released_gateway();
    let state_dir = &fixture.config.state_dir;
    let load_state = || crate::state::State::load(state_dir, &fixture.config.ports).unwrap();
    let path = original_cgroup.strip_prefix('/').unwrap();
    let release = load_state().released_cgroups[path].clone();
    let clock = Arc::new(TestClock::default());
    let worker = gateway_worker(&fixture, service.clone(), clock.clone());
    assert_eq!(
        worker
            .reconcile(&fresh, &mut AttemptSchedule::default())
            .unwrap(),
        Disposition::Completed
    );
    assert_eq!(serving_bindings(&service), BTreeSet::from([fresh.clone()]));
    assert_ne!(fixture.host.log().processes[&88].cgroup, original_cgroup);
    let mut schedule = AttemptSchedule::default();
    let at = fail_reclaim_save(&fixture, &worker, &recovered, &mut schedule);
    let staged = load_state();
    assert!(
        staged.scopes[&release.scope_id]
            .bindings
            .contains_key(&recovered)
    );
    assert_eq!(staged.released_cgroups[path], release);

    let generation = detach_other_binding_during_reclaim(
        &fixture,
        &worker,
        &restored.scope_id,
        &fresh,
        &original_cgroup,
        reparent_child,
    );
    let projection = load_state();
    assert!(
        !projection.scopes[&release.scope_id]
            .bindings
            .contains_key(&fresh)
    );
    assert_eq!(projection.released_cgroups.get(path), Some(&release));

    drop(worker);
    drop(service);
    let service = fixture.service();
    service.recover().unwrap();
    assert_eq!(load_state().released_cgroups[path], release);
    let pap = automatic_gateway_pap(&fixture, service.clone());
    pap.sweep_deleting_scopes().unwrap();
    service
        .resume_observed(&restored.scope_id, generation, &[process(77)])
        .unwrap();
    assert!(!fixture.rules().contains("counter redirect"));
    let worker = gateway_worker(&fixture, service.clone(), clock.clone());
    clock.0.store(at, Ordering::Relaxed);
    if reparent_child {
        let before = fixture.host.log().rules.len();
        let Disposition::Failed { error } = worker.reconcile(&recovered, &mut schedule).unwrap()
        else {
            panic!("expected pending reclaim to reject a process outside the tree");
        };
        assert_eq!(error.code, "GATEWAY_CANONICAL_BINDING_CONFLICT");
        assert!(serving_bindings(&service).is_empty());
        assert!(
            fixture.host.log().rules[before..]
                .iter()
                .all(|rules| !rules.contains("counter redirect"))
        );
        assert_eq!(load_state().released_cgroups[path], release);
        return;
    }
    assert_eq!(
        worker.reconcile(&recovered, &mut schedule).unwrap(),
        Disposition::Completed
    );

    assert_eq!(
        fixture
            .repository
            .get_binding(&recovered)
            .unwrap()
            .status
            .phase,
        BindingStatus::Ready
    );
    assert_eq!(serving_bindings(&service), BTreeSet::from([recovered]));
    assert_eq!(fixture.host.log().moves, [77, 79, 88]);
    assert_eq!(fixture.host.log().processes[&79].cgroup, original_cgroup);
    assert_eq!(fixture.rules().matches("counter redirect").count(), 1);
    // Recovery prunes the record once PAP has confirmed the current owner.
    assert_eq!(load_state().released_cgroups[path], release);
    drop(worker);
    drop(pap);
    drop(service);
    fixture.service().recover().unwrap();
    assert!(!load_state().released_cgroups.contains_key(path));
}

fn fail_reclaim_save(
    fixture: &Fixture,
    worker: &asc_pcp::BindingReconciler,
    id: &ResourceId,
    schedule: &mut asc_pcp::AttemptSchedule,
) -> u64 {
    // Fail the ownership save after its renamed projection becomes visible.
    crate::files::FAIL_NEXT_DIRECTORY_SYNC.set(Some(fixture.config.state_dir.clone()));
    let disposition = worker.reconcile(id, schedule).unwrap();
    let asc_pcp::Disposition::RetryAt { at } = disposition else {
        panic!("expected a retry after the final save failed, got {disposition:?}");
    };
    let status = fixture.repository.get_binding(id).unwrap().status;
    assert_ne!(status.phase, BindingStatus::Ready);
    let error = status.error.unwrap();
    assert_eq!(error.kind, FailureKind::Retryable);
    assert_eq!(error.code, "GATEWAY_INTERNAL_ERROR");
    assert_eq!(fixture.rules(), crate::nft::render_delete());
    assert!(!fixture.host.log().active);
    assert!(!fixture.config.runtime_dir.exists());
    at
}

fn detach_other_binding_during_reclaim(
    fixture: &Fixture,
    worker: &asc_pcp::BindingReconciler,
    scope_id: &ResourceId,
    other: &ResourceId,
    original_cgroup: &str,
    reparent_child: bool,
) -> u64 {
    use asc_pcp::{AttemptSchedule, Disposition};

    let generation = fixture
        .repository
        .automatic_scope_generation(scope_id)
        .unwrap()
        .unwrap();
    {
        let mut host = fixture.host.log();
        host.processes.get_mut(&77).unwrap().cgroup = "/user.slice".into();
        host.processes.remove(&88).unwrap();
        if reparent_child {
            host.processes.get_mut(&79).unwrap().parent = 0;
        }
    }
    fixture
        .repository
        .sync_observed_scope_instances(
            scope_id,
            &[process(77)],
            &BTreeMap::from([(process(77), UID)]),
            Some(generation),
        )
        .unwrap();
    let before = fixture.host.log().rules.len();
    assert_eq!(
        worker
            .reconcile(other, &mut AttemptSchedule::default())
            .unwrap(),
        Disposition::Completed
    );
    let mut host = fixture.host.log();
    assert!(
        host.rules[before..]
            .iter()
            .all(|rules| !rules.contains("counter redirect"))
    );
    host.processes.get_mut(&77).unwrap().cgroup = original_cgroup.to_owned();
    generation
}

#[derive(Clone, Copy)]
enum ReclaimCase {
    Stable,
    Fork { skip_first_read: bool },
    Churn,
    Omission,
    Foreign { skip_first_read: bool },
}

struct MembershipChange {
    path: String,
    pids: std::ops::Range<u32>,
    foreign: bool,
}

impl MembershipChange {
    fn arm(mut self, log: &mut HostLog, skip_first_read: bool) {
        log.on_scope_read = Some((
            self.path.clone(),
            Box::new(move |log| {
                assert_eq!(log.last_tree_root, 77);
                if !skip_first_read {
                    let pid = self.pids.next().unwrap();
                    let mut child = TestProcess::new(if self.foreign { 0 } else { 77 });
                    child.cgroup.clone_from(&log.processes[&77].cgroup);
                    if self.foreign {
                        child.cgroup.push_str("/nested");
                    }
                    log.processes.insert(pid, child);
                }
                if !self.pids.is_empty() {
                    self.arm(log, false);
                }
                Ok(())
            }),
        ));
    }
}

struct ReleasedGateway {
    fixture: Fixture,
    service: Arc<GatewayService>,
    restored: PreparedScope,
    original_cgroup: String,
    recovered: ResourceId,
    fresh: ResourceId,
}

fn prepare_released_gateway() -> ReleasedGateway {
    use asc_pcp::{AttemptSchedule, Disposition};

    let fixture = Fixture::new();
    fixture.key(REAL);
    let replacement = second_pair(&fixture);
    let service = fixture.service();
    let pap = automatic_gateway_pap(&fixture, service.clone());
    let policy = QODER.replace("== 1000", &format!("== {UID}"));
    source(&fixture, 1, &policy);
    pap.sweep_deleting_scopes().unwrap();
    let scope = fixture
        .repository
        .list_scopes(1, 0)
        .unwrap()
        .items
        .remove(0);
    service.enable().unwrap();
    fixture
        .host
        .log()
        .processes
        .extend([(77, TestProcess::new(0)), (79, TestProcess::new(77))]);
    let worker = gateway_worker(&fixture, service.clone(), Arc::new(TestClock::default()));
    let reconcile = |worker: &asc_pcp::BindingReconciler, id: &ResourceId| {
        assert_eq!(
            worker
                .reconcile(id, &mut AttemptSchedule::default())
                .unwrap(),
            Disposition::Completed,
            "{id}"
        );
    };
    let old = discover_shared(&fixture, &scope)
        .remove(0)
        .binding
        .spec
        .binding_id;
    reconcile(&worker, &old);
    assert_eq!(serving_bindings(&service), BTreeSet::from([old.clone()]));
    let original_cgroup = fixture.host.log().processes[&77].cgroup.clone();

    // This revision contains the file restriction but no credential route.
    source(&fixture, 2, policy.split("@id").next().unwrap());
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(published(&fixture), []);
    assert!(!fixture.rules().contains("counter redirect"));
    reconcile(&worker, &old);
    pap.sweep_deleting_scopes().unwrap();
    assert!(matches!(
        fixture.repository.get_binding(&old),
        Err(asc_pap::PapError::NotFound)
    ));
    assert!(matches!(
        fixture.repository.get_scope(&scope.scope_id),
        Err(asc_pap::PapError::NotFound)
    ));
    assert_eq!(fixture.host.log().processes[&77].cgroup, original_cgroup);

    drop(worker);
    drop(pap);
    drop(service);
    let service = fixture.service();
    service.recover().unwrap();
    let pap = automatic_gateway_pap(&fixture, service.clone());
    // Closing the last Scope retires its credential. Restore with a newly registered pair.
    source_with_pair(&fixture, "qoder", 3, &policy, &replacement);
    pap.sweep_deleting_scopes().unwrap();
    let restored = fixture.repository.get_scope(&scope.scope_id).unwrap();
    assert_eq!(published(&fixture).len(), 1);
    assert!(!fixture.rules().contains("counter redirect"));

    fixture.host.log().processes.insert(88, TestProcess::new(0));
    let selected = [process(77), process(88)];
    let generation = fixture
        .repository
        .automatic_scope_generation(&restored.scope_id)
        .unwrap();
    let mut bindings = fixture
        .repository
        .sync_observed_scope_instances(
            &restored.scope_id,
            &selected,
            &BTreeMap::from([(selected[0].clone(), UID), (selected[1].clone(), UID)]),
            generation,
        )
        .unwrap();
    bindings.sort_by_key(|receipt| receipt.binding.spec.scope.instance.process().unwrap().pid);
    let [recovered, fresh] = bindings
        .try_into()
        .map(|receipts: [_; 2]| receipts.map(|receipt| receipt.binding.spec.binding_id))
        .unwrap();
    assert_ne!(recovered, old);
    ReleasedGateway {
        fixture,
        service,
        restored,
        original_cgroup,
        recovered,
        fresh,
    }
}

fn check_released_cgroup_recovery(case: ReclaimCase) {
    use asc_pcp::{AttemptSchedule, Disposition};

    let ReleasedGateway {
        fixture,
        service,
        original_cgroup,
        recovered,
        fresh,
        ..
    } = prepare_released_gateway();
    let clock = Arc::new(TestClock::default());
    let worker = gateway_worker(&fixture, service.clone(), clock.clone());
    let foreign = matches!(case, ReclaimCase::Foreign { .. });
    let expect_retry = matches!(case, ReclaimCase::Churn | ReclaimCase::Omission);
    let change = match case {
        ReclaimCase::Stable => None,
        ReclaimCase::Fork { skip_first_read } | ReclaimCase::Foreign { skip_first_read } => {
            Some((skip_first_read, 90..91))
        }
        ReclaimCase::Churn => Some((false, 90..94)),
        ReclaimCase::Omission => {
            fixture.host.log().omitted_tree_pid = Some(79);
            None
        }
    };
    if let Some((skip_first_read, pids)) = change {
        MembershipChange {
            path: original_cgroup.clone(),
            pids,
            foreign,
        }
        .arm(&mut fixture.host.log(), skip_first_read);
    }
    let before = fixture.host.log().rules.len();
    let mut schedule = AttemptSchedule::default();
    let disposition = worker.reconcile(&recovered, &mut schedule).unwrap();
    assert!(fixture.host.log().on_scope_read.is_none());
    if foreign || expect_retry {
        let status = fixture.repository.get_binding(&recovered).unwrap().status;
        assert!(serving_bindings(&service).is_empty());
        assert!(
            fixture.host.log().rules[before..]
                .iter()
                .all(|rules| !rules.contains("counter redirect"))
        );
        if foreign {
            assert_eq!(status.phase, BindingStatus::ApplyFailed);
            let error = status.error.unwrap();
            assert_eq!(error.kind, FailureKind::Rejected);
            assert_eq!(error.code, "GATEWAY_CANONICAL_BINDING_CONFLICT");
            assert_eq!(disposition, Disposition::Failed { error });
            assert_eq!(fixture.host.log().moves, [77, 79]);
            return;
        }
        let Disposition::RetryAt { at } = disposition else {
            panic!(
                "expected automatic retry for continued membership changes, got {disposition:?}"
            );
        };
        let error = status.error.unwrap();
        assert_eq!(error.kind, FailureKind::Retryable);
        assert_eq!(error.code, "GATEWAY_NOT_READY");
        fixture.host.log().omitted_tree_pid = None;
        clock.0.store(at, Ordering::Relaxed);
        assert_eq!(
            worker.reconcile(&recovered, &mut schedule).unwrap(),
            Disposition::Completed
        );
    } else {
        assert_eq!(disposition, Disposition::Completed);
    }
    assert_recovered_routes(
        &fixture,
        &service,
        &worker,
        recovered,
        fresh,
        &original_cgroup,
    );
}

fn assert_recovered_routes(
    fixture: &Fixture,
    service: &GatewayService,
    worker: &asc_pcp::BindingReconciler,
    recovered: ResourceId,
    fresh: ResourceId,
    original_cgroup: &str,
) {
    use asc_pcp::{AttemptSchedule, Disposition};

    assert_eq!(
        worker
            .reconcile(&fresh, &mut AttemptSchedule::default())
            .unwrap(),
        Disposition::Completed
    );
    for id in [&recovered, &fresh] {
        let status = fixture.repository.get_binding(id).unwrap().status;
        assert_eq!(status.phase, BindingStatus::Ready, "{status:?}");
    }
    assert_eq!(
        serving_bindings(service),
        BTreeSet::from([recovered, fresh])
    );
    assert_eq!(fixture.host.log().moves, [77, 79, 88]);
    assert_eq!(fixture.host.log().processes[&79].cgroup, original_cgroup);
    assert_eq!(fixture.rules().matches("counter redirect").count(), 2);
    let projection =
        crate::state::State::load(&fixture.config.state_dir, &fixture.config.ports).unwrap();
    assert!(
        !projection
            .released_cgroups
            .contains_key(original_cgroup.strip_prefix('/').unwrap())
    );
}

#[test]
fn released_cgroups_require_the_same_scope_uid_and_live_tree() {
    use asc_pcp::{AttemptSchedule, Disposition};

    for (fault, code) in [
        ("other scope", "GATEWAY_CANONICAL_BINDING_CONFLICT"),
        ("foreign UID", "GATEWAY_PROCESS_IDENTITY_REJECTED"),
        ("recorded UID differs", "GATEWAY_CANONICAL_BINDING_CONFLICT"),
        ("PID reused", "GATEWAY_CANONICAL_BINDING_CONFLICT"),
        ("boot changed", "GATEWAY_CANONICAL_BINDING_CONFLICT"),
        (
            "PID namespace changed",
            "GATEWAY_CANONICAL_BINDING_CONFLICT",
        ),
        ("unrecorded cgroup", "GATEWAY_CANONICAL_BINDING_CONFLICT"),
        ("reparented member", "GATEWAY_CANONICAL_BINDING_CONFLICT"),
    ] {
        let fixture = Fixture::new();
        fixture.key(REAL);
        let service = fixture.service();
        let pair = fixture.pair_id();
        let mut scope = grant_for(&fixture, "first", 1, UID, &pair, "original");
        publish(&service, None, &scope, &[]).unwrap();
        service.enable().unwrap();
        fixture
            .host
            .log()
            .processes
            .extend([(77, TestProcess::new(0)), (79, TestProcess::new(77))]);
        let worker = gateway_worker(&fixture, service.clone(), Arc::new(TestClock::default()));
        let old = discover_shared(&fixture, &scope)
            .remove(0)
            .binding
            .spec
            .binding_id;
        let reconcile = |id| {
            worker
                .reconcile(id, &mut AttemptSchedule::default())
                .unwrap()
        };
        assert_eq!(reconcile(&old), Disposition::Completed);
        let cgroup = fixture.host.log().processes[&77].cgroup.clone();
        fixture
            .repository
            .sync_observed_scope_instances(
                &scope.scope_id,
                &[],
                &BTreeMap::new(),
                fixture
                    .repository
                    .automatic_scope_generation(&scope.scope_id)
                    .unwrap(),
            )
            .unwrap();
        assert_eq!(reconcile(&old), Disposition::Completed);
        assert!(!fixture.rules().contains("counter redirect"));

        let path = cgroup.strip_prefix('/').unwrap();
        assert_eq!(
            service.lock().state.released_cgroups[path].process,
            process(77)
        );
        let observed = inject_reclaim_fault(&fixture, &service, &mut scope, &cgroup, fault);
        let generation = fixture
            .repository
            .automatic_scope_generation(&scope.scope_id)
            .unwrap();
        let binding = fixture
            .repository
            .sync_observed_scope_instances(
                &scope.scope_id,
                std::slice::from_ref(&observed),
                &BTreeMap::from([(observed.clone(), UID)]),
                generation,
            )
            .unwrap()
            .remove(0)
            .binding
            .spec
            .binding_id;
        let Disposition::Failed { error } = reconcile(&binding) else {
            panic!("expected terminal rejection for {fault}");
        };
        assert_eq!(error.kind, FailureKind::Rejected, "{fault}");
        assert_eq!(error.code, code, "{fault}");
        assert!(!fixture.rules().contains("counter redirect"), "{fault}");
        assert_eq!(fixture.host.log().moves, [77, 79], "{fault}");
    }
}

fn inject_reclaim_fault(
    fixture: &Fixture,
    service: &GatewayService,
    scope: &mut PreparedScope,
    cgroup: &str,
    fault: &str,
) -> CanonicalProcess {
    let path = cgroup.strip_prefix('/').unwrap();
    let mut observed = process(77);
    match fault {
        "other scope" => {
            *scope = grant_for(fixture, "other", 1, UID, &fixture.pair_id(), "other");
            publish(service, None, scope, &[]).unwrap();
        }
        "foreign UID" => fixture.host.log().processes.get_mut(&77).unwrap().uid = UID + 1,
        "recorded UID differs" => {
            service
                .lock()
                .state
                .released_cgroups
                .get_mut(path)
                .unwrap()
                .uid = UID + 1;
        }
        "PID reused" => {
            observed.start_time += 1;
            fixture.host.log().processes.get_mut(&77).unwrap().start = observed.start_time;
        }
        "boot changed" | "PID namespace changed" => {
            if fault == "boot changed" {
                observed.boot_id = "boot-2".into();
            } else {
                observed.pid_namespace = "pid:[2]".into();
            }
            fixture.host.log().fence =
                Some((observed.boot_id.clone(), observed.pid_namespace.clone()));
        }
        "unrecorded cgroup" => {
            observed = process(88);
            let mut process = TestProcess::new(0);
            process.cgroup = cgroup.replace("-77-", "-88-");
            fixture.host.log().processes.insert(88, process);
        }
        "reparented member" => {
            fixture.host.log().processes.get_mut(&79).unwrap().parent = 0;
        }
        _ => unreachable!(),
    }
    observed
}

#[test]
fn detaching_an_unconfirmed_binding_does_not_record_a_release() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let scope = grant_for(&fixture, "first", 1, UID, &fixture.pair_id(), "original");
    publish(&service, None, &scope, &[]).unwrap();
    service.enable().unwrap();
    let binding = fixture.instance(&scope, 77, &[]).remove(0);
    let client = GatewayBindingClient::new(service.clone());
    let prepared = Fixture::prepared(&client, &binding);
    assert!(client.create(&prepared).error.is_none());
    let cgroup = fixture.host.log().processes[&77].cgroup.clone();
    assert_eq!(fixture.host.log().moves, [77]);
    assert_eq!(
        fixture
            .repository
            .get_binding_snapshot(&binding.binding_id)
            .unwrap()
            .deployments,
        []
    );
    assert!(client.delete(&[prepared.target]).error.is_none());
    assert!(!fixture.rules().contains("counter redirect"));
    assert_eq!(fixture.host.log().processes[&77].cgroup, cgroup);
    let state =
        crate::state::State::load(&fixture.config.state_dir, &fixture.config.ports).unwrap();
    assert!(state.released_cgroups.is_empty());
    assert!(
        state
            .scopes
            .values()
            .all(|domain| domain.bindings.is_empty())
    );
}

#[test]
fn binding_retries_wait_for_republication_after_gateway_withdrawal() {
    use asc_pcp::{AttemptSchedule, Disposition};
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let first = shared_revision(&fixture, 1);
    publish(&service, None, &first, &[]).unwrap();
    service.enable().unwrap();
    fixture.host.log().processes.insert(77, TestProcess::new(0));
    let clock = Arc::new(TestClock::default());
    let worker = gateway_worker(&fixture, service.clone(), clock.clone());
    for receipt in discover_shared(&fixture, &first) {
        assert_eq!(
            worker
                .reconcile(&receipt.spec.binding_id, &mut AttemptSchedule::default())
                .unwrap(),
            Disposition::Completed
        );
    }
    let next = shared_revision(&fixture, 2);
    publish(&service, Some(&first), &next, &[]).unwrap();
    let [a, b]: [_; 2] = discover_shared(&fixture, &next).try_into().unwrap();
    let [a, b] = [a, b].map(|receipt| receipt.binding.spec.binding_id);
    let mut a_schedule = AttemptSchedule::default();
    let mut b_schedule = AttemptSchedule::default();
    fixture.host.log().failed_operation = Some("publish routes");
    let Disposition::RetryAt { at: a_due } = worker.reconcile(&a, &mut a_schedule).unwrap() else {
        panic!("expected a retry after both route installs failed");
    };
    assert!(!fixture.host.log().active);
    assert_eq!(fixture.rules(), crate::nft::render_delete());
    fixture.host.log().failed_operation = None;
    let Disposition::RetryAt { at: b_due } = worker.reconcile(&b, &mut b_schedule).unwrap() else {
        panic!("a sibling Binding completed while the gateway was stopped");
    };
    assert!(!service.status(UID).ready);
    assert!(!fixture.rules().contains("counter redirect"));

    // The periodic PAP reconciliation sees the same candidate after the fault clears.
    publish(&service, Some(&next), &next, &[]).unwrap();
    assert!(service.status(UID).ready);
    clock.0.store(a_due.max(b_due), Ordering::Relaxed);
    for (id, schedule) in [(&a, &mut a_schedule), (&b, &mut b_schedule)] {
        assert_eq!(
            worker.reconcile(id, schedule).unwrap(),
            Disposition::Completed
        );
        assert_eq!(
            fixture.repository.get_binding(id).unwrap().status.phase,
            BindingStatus::Ready
        );
    }
    assert_eq!(serving_bindings(&service), BTreeSet::from([a, b]));
    assert_eq!(fixture.rules().matches("counter redirect").count(), 1);
}

#[test]
fn splitting_one_listener_withdraws_both_superseded_grants_on_rejection() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let a = fixture.pair_id();
    let b = second_pair(&fixture);
    let service = fixture.service();
    let mut shared = grant_for(&fixture, "github", 1, UID, &a, "shared");
    shared
        .policy_snapshots
        .extend(grant_for(&fixture, "gitlab", 1, UID, &b, "shared").policy_snapshots);
    publish(&service, None, &shared, &[]).unwrap();
    service.enable().unwrap();
    assert_eq!(published(&fixture)[0].rules.len(), 2);
    let first = grant_for(&fixture, "github", 2, UID + 1, &a, "owner-a");
    let second = grant_for(&fixture, "gitlab", 2, UID + 2, &b, "owner-b");
    let mut invalid = second.clone();
    invalid.owner_uid = Some(0);
    assert!(
        publish(
            &service,
            None,
            &first,
            &[(Some(&shared), None), (None, Some(&invalid))]
        )
        .is_err()
    );
    assert!(published(&fixture).is_empty());
    assert_eq!(
        fixture.repository.get_scope(&shared.scope_id).unwrap(),
        shared
    );
    assert!(matches!(
        fixture.repository.get_scope(&first.scope_id),
        Err(asc_pap::PapError::NotFound)
    ));
    publish(
        &service,
        None,
        &first,
        &[(Some(&shared), None), (None, Some(&second))],
    )
    .unwrap();
    let plans = published(&fixture);
    assert_eq!(plans.len(), 2);
    for (scope, key) in [(&first, a), (&second, b)] {
        let plan = plans
            .iter()
            .find(|p| p.scope_id.as_str() == scope.scope_id.as_str())
            .unwrap();
        assert_eq!(plan.credentials, vec![key]);
        assert_eq!(
            fixture.repository.get_scope(&scope.scope_id).unwrap(),
            *scope
        );
    }
    assert_eq!(
        fixture
            .repository
            .get_scope(&shared.scope_id)
            .unwrap()
            .status,
        ScopeStatus::Deleting
    );
}

#[test]
fn recovering_a_shared_automatic_scope_restores_only_its_live_credential() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let retired = fixture.pair_id();
    let live = second_pair(&fixture);
    let service = fixture.service();
    let mut shared = grant_for(&fixture, "github", 1, UID, &retired, "shared");
    shared
        .policy_snapshots
        .extend(grant_for(&fixture, "gitlab", 1, UID, &live, "shared").policy_snapshots);
    publish(&service, None, &shared, &[]).unwrap();
    service.enable().unwrap();
    service.remove_key(retired.as_str()).unwrap();
    let updated_b = source_with_pair(
        &fixture,
        "gitlab",
        2,
        &QODER
            .replace("qoder-github", "gitlab")
            .replace("== 1000", &format!("== {UID}"))
            .replace("api.github.com", "new.example.com"),
        &live,
    );
    let mut updated = shared.clone();
    updated.policy_snapshots[1] = candidate(&updated_b, "shared", UID, &["policy1"])
        .policy_snapshots
        .remove(0);
    publish(&service, Some(&shared), &updated, &[]).unwrap();
    let live_plan = published(&fixture);
    assert_eq!(live_plan.len(), 1);
    assert_eq!(live_plan[0].credentials, vec![live]);
    assert_eq!(live_plan[0].rules.len(), 1);
    assert_eq!(live_plan[0].rules[0].matcher.host, "new.example.com");
    let status = service.status(UID);
    let Some(crate::AutomaticPublication::Serving { policies, .. }) = &status.scopes[0].automatic
    else {
        panic!("expected the shared listener to keep serving the live policy");
    };
    assert_eq!(policies.len(), 1);
    assert_eq!(policies[0].policy_id.as_str(), "gitlab");
    assert_eq!(policies[0].policy_revision.get(), 2);
    drop(service);
    let restarted = fixture.service();
    restarted.recover().unwrap();
    assert!(published(&fixture).is_empty());
    publish(&restarted, Some(&updated), &updated, &[]).unwrap();
    assert_eq!(published(&fixture), live_plan);

    // Reusing the same retired pair for a new destination on the same Scope is a new grant.
    let changed_a = source_with_pair(
        &fixture,
        "github",
        2,
        &QODER
            .replace("qoder-github", "github")
            .replace("== 1000", &format!("== {UID}"))
            .replace("api.github.com", "unapproved.example.com"),
        &retired,
    );
    let mut rejected = updated.clone();
    rejected.policy_snapshots[0] = candidate(&changed_a, "shared", UID, &["policy1"])
        .policy_snapshots
        .remove(0);
    assert!(publish(&restarted, Some(&updated), &rejected, &[]).is_err());
    let mut new_target = rejected;
    new_target.scope_id = ResourceId::new("other").unwrap();
    assert!(publish(&restarted, None, &new_target, &[]).is_err());
    assert!(published(&fixture).is_empty());
}

#[test]
fn deleted_grant_stays_withdrawn_when_another_scope_republishes() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let a = named_source(
        &fixture,
        "a",
        1,
        &QODER.replace("== 1000", &format!("== {UID}")),
    );
    let b = named_source(
        &fixture,
        "b",
        1,
        &QODER
            .replace("api.github.com", "b.example.com")
            .replace("== 1000", &format!("== {UID}")),
    );
    let mut shared = candidate(&a, "shared", UID, &["policy1"]);
    shared
        .policy_snapshots
        .extend(candidate(&b, "shared", UID, &["policy1"]).policy_snapshots);
    publish(&service, None, &shared, &[]).unwrap();
    service.enable().unwrap();
    let client = GatewayBindingClient::new(service.clone());
    ready_binding(&fixture, &client, &shared, 77, &[]);
    let prohibition = named_source(
        &fixture,
        "c",
        1,
        r#"forbid(principal,action,resource is SecCore::HttpEndpoint) when { resource.host == "api.github.com" };"#,
    );
    let mut invalid = shared.clone();
    invalid
        .policy_snapshots
        .extend(candidate(&prohibition, "shared", UID, &["policy0"]).policy_snapshots);
    assert!(publish(&service, Some(&shared), &invalid, &[]).is_err());
    assert_eq!(published(&fixture)[0].rules.len(), 2);
    fixture
        .repository
        .delete_policy_revision(&a.policy_id, a.revision)
        .unwrap();
    invalid
        .policy_snapshots
        .retain(|p| p.policy_id != a.policy_id);
    assert!(publish(&service, Some(&shared), &invalid, &[]).is_err());
    assert!(published(&fixture).is_empty());
    let manual = fixture.scope("unrelated", 1);
    service.prepare_scope(&manual).unwrap();
    let plans = published(&fixture);
    assert_eq!(plans.len(), 1);
    assert_eq!(plans[0].scope_id.as_str(), "unrelated");
    assert_eq!(fixture.rules().matches("counter redirect").count(), 0);
}

#[test]
fn disable_reports_routed_bindings_until_nft_withdraws_them() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let scope = grant_for(&fixture, "grant", 1, UID, &fixture.pair_id(), "auto");
    publish(&service, None, &scope, &[]).unwrap();
    service.enable().unwrap();
    let binding = ready_binding(
        &fixture,
        &GatewayBindingClient::new(service.clone()),
        &scope,
        77,
        &[],
    );
    let installed = fixture.host.log().installed_rules.clone().unwrap();
    assert!(installed.contains("counter redirect"));
    fixture.host.log().failed_operation = Some("unroute");
    assert!(service.disable().is_err());
    assert_eq!(
        fixture.host.log().installed_rules.as_ref(),
        Some(&installed)
    );
    assert_eq!(
        serving_bindings(&service),
        BTreeSet::from([binding.binding_id])
    );

    fixture.host.log().failed_operation = Some("stop");
    assert!(service.disable().is_err());
    assert!(fixture.host.log().installed_rules.is_none());
    assert!(serving_bindings(&service).is_empty());
}

#[test]
fn failed_publication_allows_an_unchanged_sibling_scope_to_restore_its_listener() {
    let fixture = Fixture::new();
    fixture.key(REAL);
    let service = fixture.service();
    let pair = fixture.pair_id();
    let serving = grant_for(&fixture, "first", 1, UID, &pair, "first");
    publish(&service, None, &serving, &[]).unwrap();
    service.enable().unwrap();
    let other = grant_for(&fixture, "other", 1, UID + 1, &pair, "other");
    fixture.host.log().failed_operation = Some("publish routes");
    assert!(publish(&service, None, &other, &[]).is_err());
    assert!(!fixture.host.log().active);
    fixture.host.log().failed_operation = None;

    publish(&service, Some(&serving), &serving, &[]).unwrap();
    assert!(service.status(UID).ready);
    let plans = published(&fixture);
    assert_eq!(plans.len(), 1);
    assert_eq!(plans[0].scope_id.as_str(), serving.scope_id.as_str());
}

#[test]
fn listener_fault_withdraws_traffic_like_manual_publication_and_initial_auto_assignment_retries() {
    for automatic in [false, true] {
        let fixture = Fixture::new();
        fixture.key(REAL);
        let service = fixture.service();
        service.enable().unwrap();
        let scope = if automatic {
            candidate(
                &source(&fixture, 1, &QODER.replace("== 1000", &format!("== {UID}"))),
                "first-auto",
                UID,
                &["policy1"],
            )
        } else {
            fixture.scope("first-manual", 1)
        };
        fixture.host.log().failed_operation = Some("publish routes");
        let result = if automatic {
            publish(&service, None, &scope, &[])
        } else {
            service.prepare_scope(&scope)
        };
        assert!(result.is_err());
        assert!(!service.status(UID).ready);
        assert!(!fixture.host.log().active);
        assert_eq!(fixture.rules(), crate::nft::render_delete());
        if automatic {
            assert!(matches!(
                fixture.repository.get_scope(&scope.scope_id),
                Err(asc_pap::PapError::NotFound)
            ));
            assert!(
                service.status(UID).scopes.is_empty(),
                "the failed initial publication must release its unused listener port"
            );
            assert!(
                fixture.service().status(UID).scopes.is_empty(),
                "the reservation must also be removed from durable state"
            );
            {
                let mut host = fixture.host.log();
                host.failed_operation = Some("stop");
                host.owner_sensitive_on_start = true;
            }
            // The late owner check fails after startup. If the proxy cannot be
            // stopped, retain the reservation so recovery fences its old listener.
            assert!(publish(&service, None, &scope, &[]).is_err());
            assert_eq!(service.status(UID).scopes.len(), 1);
            assert_eq!(fixture.service().status(UID).scopes.len(), 1);
            fixture.host.log().owner_sensitive_on_start = false;
            drop(service);
            fixture.host.log().failed_operation = None;
            let restarted = fixture.service();
            restarted.recover().unwrap();
            publish(&restarted, None, &scope, &[]).unwrap();
            assert_eq!(published(&fixture)[0].credentials, vec![fixture.pair_id()]);
        }
    }
}
