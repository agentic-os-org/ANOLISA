//! Exercise production route composition with `SQLite` and bounded scripted PEP clients.

use super::*;
use asc_foundation_types::{ResourceId, Revision};
use asc_pap::PapRepository;
use asc_pcp::{DeploymentReport, Observation, PreparedApply, Presence, TargetRef};
use asc_policy_repository::BindingIntentReceipt;
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use asc_policy_types::binding::BindingStatus;
use asc_policy_types::policy::CredentialBinding;
use asc_policy_types::scope::{PreparedScope, ProcessMatcher, ScopeSelector, ScopeStatus};
use asc_policy_types::{authoring::PolicySource, cedar::CedarPolicySource};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};

fn fixture() -> serde_json::Value {
    serde_json::from_str(include_str!(
        "../../../../fixtures/reconciliation/mixed-file-network.json"
    ))
    .unwrap()
}

fn source() -> String {
    fixture()["binding"]["policy"]["template"]["content"]["text"]
        .as_str()
        .unwrap()
        .into()
}

fn source_with_file_permit() -> String {
    format!(
        r#"{} permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File) when {{ resource.path == "/work/data" }};"#,
        source()
    )
}

#[derive(Default)]
struct TestClock(AtomicU64);
impl Clock for TestClock {
    fn now_ms(&self) -> u64 {
        self.0.load(Ordering::SeqCst)
    }
}

struct Client {
    route: &'static str,
    binding: PreparedBinding,
    repository: Arc<SqlitePolicyRepository>,
    calls: Arc<Mutex<Vec<String>>>,
    fail_prepare: AtomicBool,
    fail_create: AtomicBool,
    fail_delete: AtomicBool,
}
impl Client {
    fn record(&self, operation: &str) {
        self.calls
            .lock()
            .unwrap()
            .push(format!("{}:{operation}", self.route));
    }
    fn report(targets: &[TargetRef], presence: Presence, fail: bool) -> DeploymentReport {
        if fail {
            return DeploymentReport {
                observations: vec![],
                error: Some(Failure::new(
                    FailureKind::Retryable,
                    "TEST_TARGET_UNAVAILABLE",
                )),
            };
        }
        DeploymentReport {
            observations: targets
                .iter()
                .map(|target| Observation {
                    target: target.clone(),
                    presence,
                })
                .collect(),
            error: None,
        }
    }
}
impl TargetDeploymentClient for Client {
    fn prepare_apply(&self, plan: &TargetBindingPlan) -> Result<PreparedApply, Failure> {
        self.record("prepare");
        if self.fail_prepare.swap(false, Ordering::SeqCst) {
            return Err(Failure::new(FailureKind::Retryable, "TEST_PREPARE_FAILED"));
        }
        if self.route == "gateway" {
            assert_eq!(plan.format, fixture()["expectedFormats"]["gateway"]);
            let plan: asc_gateway_plan::GatewayBindingPlan =
                serde_json::from_slice(&plan.content).unwrap();
            assert!(plan.source.matches(&self.binding));
            assert_eq!(
                serde_json::to_value(&plan.network).unwrap(),
                fixture()["expectedGatewayNetwork"]
            );
            assert!(!serde_json::to_string(&plan).unwrap().contains("/work/data"));
        } else {
            let plan: asc_policy_translator_agentsight::AgentSightBindingPlan =
                serde_json::from_slice(&plan.content).unwrap();
            assert_eq!(plan.source.binding_id, self.binding.binding_id);
            assert_eq!(plan.source.policy_revision, self.binding.policy.revision);
            let protection: serde_json::Value = serde_json::from_str(&plan.policy.content).unwrap();
            assert_eq!(protection, fixture()["expectedFileProtection"]);
        }
        Ok(PreparedApply {
            target: TargetRef {
                route: self.route.into(),
                id: self.binding.binding_id.to_string(),
                cleanup: vec![1],
            },
            format: plan.format.clone(),
            content: plan.content.clone(),
        })
    }
    fn create(&self, prepared: &PreparedApply) -> DeploymentReport {
        let state = self
            .repository
            .get_binding_state(&self.binding.binding_id)
            .unwrap()
            .unwrap();
        assert_eq!(state.binding.status.phase, BindingStatus::Applying);
        assert!(
            state
                .deployments
                .iter()
                .any(|d| d.target == prepared.target && d.presence == Presence::Unknown)
        );
        self.record("create");
        Self::report(
            std::slice::from_ref(&prepared.target),
            Presence::Present,
            self.fail_create.swap(false, Ordering::SeqCst),
        )
    }
    fn update(&self, previous: &[TargetRef], prepared: &PreparedApply) -> DeploymentReport {
        assert!(
            previous.is_empty(),
            "retry must not delete a sibling backend"
        );
        self.create(prepared)
    }
    fn delete(&self, targets: &[TargetRef]) -> DeploymentReport {
        assert!(targets.iter().all(|target| target.route == self.route));
        self.record("delete");
        Self::report(
            targets,
            Presence::Absent,
            self.fail_delete.swap(false, Ordering::SeqCst),
        )
    }
}

fn setup(source: &str) -> (Arc<SqlitePolicyRepository>, PreparedBinding) {
    let repository = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let mut seed: PreparedBinding = serde_json::from_value(fixture()["binding"].clone()).unwrap();
    seed.policy.template = serde_json::from_value(serde_json::json!({
        "language": "cedar", "content": {
            "schema": {"schemaId": "seccore.system", "revision": 3}, "text": source
        }
    }))
    .unwrap();
    seed.policy.credential_bindings = if source.contains("@modify") {
        vec![CredentialBinding {
            rule_id: "github".into(),
            pair_id: "pair-fixture".into(),
        }]
    } else {
        vec![]
    };
    repository.put_policy(&seed.policy).unwrap();
    repository
        .put_scope(&PreparedScope {
            scope_id: seed.scope.scope_id.clone(),
            selector: ScopeSelector::Process {
                matcher: ProcessMatcher::Name {
                    process_name: "worker".into(),
                },
            },
            policy_snapshots: vec![asc_pap::manual_snapshot(seed.policy).unwrap()],
            owner_uid: Some(1000),
            status: ScopeStatus::Active,
        })
        .unwrap();
    repository
        .sync_scope_instances(
            &seed.scope.scope_id,
            &[seed.scope.instance.process().unwrap().clone()],
        )
        .unwrap();
    let bindings = repository.list_bindings(10, 0).unwrap();
    assert_eq!(bindings.total, 1, "one mixed Policy creates one Binding");
    (repository, bindings.items[0].spec.clone())
}

fn client(
    route: &'static str,
    repository: &Arc<SqlitePolicyRepository>,
    binding: &PreparedBinding,
    calls: &Arc<Mutex<Vec<String>>>,
) -> Arc<Client> {
    Arc::new(Client {
        route,
        binding: binding.clone(),
        repository: repository.clone(),
        calls: calls.clone(),
        fail_prepare: AtomicBool::new(false),
        fail_create: AtomicBool::new(false),
        fail_delete: AtomicBool::new(false),
    })
}

fn factory(client: Arc<Client>) -> Arc<dyn TargetDeploymentClientFactory> {
    Arc::new(move || Ok(client.clone() as Arc<dyn TargetDeploymentClient>))
}

#[test]
fn lua_file_projection_preserves_gateway_rules_and_statement_errors() {
    let (_, binding) = setup(&source());
    let plans = target_plans(&binding, FilePolicyBackend::LuaLsm).unwrap();
    assert_eq!(
        plans
            .iter()
            .map(|(route, _)| route.as_str())
            .collect::<Vec<_>>(),
        vec![LUA_LSM_ROUTE, "gateway"]
    );
    let file: asc_lua_lsm_protocol::LuaLsmPlan =
        serde_json::from_slice(&plans[0].1.content).unwrap();
    assert_eq!(file.binding_id, binding.binding_id);
    assert_eq!(
        serde_json::to_value(&file.policy).unwrap(),
        fixture()["expectedFileProtection"]
    );
    assert_eq!(
        plans[1],
        target_plans(&binding, FilePolicyBackend::AgentSight).unwrap()[1]
    );

    let unsupported_source = source().replace("file.write", "file.exec").replace(
        " && context.input.operation == SecCore::WriteOperation::\"delete\"",
        "",
    );
    let (_, unsupported) = setup(&unsupported_source);
    assert_eq!(
        target_plans(&unsupported, FilePolicyBackend::LuaLsm)
            .unwrap_err()
            .code,
        "CEDAR_RULE_1_UNSUPPORTED_ACTION"
    );
}

#[test]
fn native_seccore_policy_is_rejected_on_the_lua_lsm_route() {
    let binding: PreparedBinding = serde_json::from_str(include_str!(
        "../../../../crates/asc-policy-types/tests/fixtures/prepared-binding.json"
    ))
    .unwrap();
    let failure = target_plans(&binding, FilePolicyBackend::LuaLsm).unwrap_err();
    assert_eq!(failure.kind, FailureKind::Rejected);
    assert_eq!(failure.code, "LUA_LSM_CEDAR_REQUIRED");
    let plans = target_plans(&binding, FilePolicyBackend::AgentSight).unwrap();
    assert_eq!(plans.len(), 1);
    assert_eq!(plans[0].0, "agentsight");
}

#[test]
fn manual_file_rejection_names_the_authored_statement_after_policy_deletion() {
    let targeted = r#"forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
        when { principal has agentType && principal.agentType == "qoder" && resource.path == "/auto" };"#;
    let manual = r#"forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
        when { resource.path == "/manual" && context.input.program == "/bin/cat" };"#;
    for preceding in [1, 11] {
        let (repository, binding) = setup(&format!("{}{manual}", targeted.repeat(preceding)));
        repository
            .delete_policy_revision(&binding.policy.policy_id, binding.policy.revision)
            .unwrap();
        let calls = Arc::new(Mutex::new(Vec::new()));
        let core = build_reconciler(
            repository.clone(),
            factory(client("agentsight", &repository, &binding, &calls)),
            None,
            Arc::new(TestClock::default()),
            FilePolicyBackend::AgentSight,
        )
        .unwrap();
        core.reconcile(&binding.binding_id, &mut AttemptSchedule::default())
            .unwrap();
        let state = repository
            .get_binding_state(&binding.binding_id)
            .unwrap()
            .unwrap();
        assert_eq!(state.binding.status.phase, BindingStatus::ApplyFailed);
        assert_eq!(
            state.binding.status.error.as_ref().unwrap().code,
            format!("CEDAR_RULE_{preceding}_UNSUPPORTED_CONDITION")
        );
        let [route] = state.binding.status.deployments.as_slice() else {
            panic!("expected the AgentSight route");
        };
        assert_eq!(route.route, "agentsight");
        assert!(matches!(
            &route.translate,
            Some(asc_policy_types::binding::TranslateStatus::Failed { error })
                if Some(error) == state.binding.status.error.as_ref()
        ));
        assert!(calls.lock().unwrap().is_empty());
    }
}

fn automatic_file_service(
    repo: Arc<SqlitePolicyRepository>,
    backend: FilePolicyBackend,
) -> asc_pap::PapService<SqlitePolicyRepository> {
    use asc_foundation_types::ResourceId;
    use asc_pap::{PapError, PapService, ScopeDiscovery, ScopeDiscoverySeed};
    struct Discovery;
    impl ScopeDiscovery for Discovery {
        fn start(&self, _: &ScopeDiscoverySeed) -> Result<(), PapError> {
            Ok(())
        }
        fn stop(&self, _: &ResourceId) -> Result<(), PapError> {
            Ok(())
        }
    }

    PapService::new(repo)
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([(
                "qoder".into(),
                ProcessMatcher::Name {
                    process_name: "qoder".into(),
                },
            )])),
            backend.deployment_selectors(),
            || {},
        )
}

#[test]
fn session_unsupported_is_observable_and_can_be_withdrawn_without_a_target() {
    use asc_policy_types::binding::{CgroupAttributes, CgroupHierarchy, CgroupIdentity};

    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let backend = FilePolicyBackend::AgentSight;
    let pap = automatic_file_service(repo.clone(), backend);
    let source = PolicySource::Cedar(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.read", resource is SecCore::File)
        when { principal has cgroupId && principal.cgroupId == "42" &&
            principal has sessionId && principal.sessionId == "A" && resource.path == "/private" };"#.into(),
    });
    let policy = pap.create_policy("session", &source).unwrap();
    pap.recover_scopes().unwrap();
    let scope = pap.list_scopes(1, 0).unwrap().items.pop().unwrap();
    let instance = CgroupIdentity {
        attributes: CgroupAttributes::Host {},
        boot_id: "a168fab6-f93d-4e62-b3ef-809658be4a40".into(),
        hierarchy: CgroupHierarchy::UnifiedV2,
        cgroup_id: 42,
    };
    let observe = || {
        repo.sync_cgroup_instance(
            &scope.scope_id,
            Some(&instance),
            repo.automatic_scope_generation(&scope.scope_id).unwrap(),
        )
        .unwrap()
    };
    let intents = observe();
    assert_eq!(intents.len(), 1);
    let binding = &intents[0].spec;
    assert_eq!(binding.scope.session_id.as_deref(), Some("A"));
    let core = build_reconciler(
        repo.clone(),
        Arc::new(|| panic!("session plan reached the process client")),
        None,
        Arc::new(TestClock::default()),
        backend,
    )
    .unwrap();
    let id = &binding.binding_id;
    let mut schedule = AttemptSchedule::default();
    core.reconcile(id, &mut schedule).unwrap();
    let failed = repo.get_binding_state(id).unwrap().unwrap();
    assert_eq!(failed.binding.status.phase, BindingStatus::ApplyFailed);
    assert_eq!(
        failed.binding.status.error.unwrap().code,
        "AGENTSIGHT_SESSION_UNSUPPORTED"
    );
    assert!(failed.deployments.is_empty());
    assert!(observe().is_empty());
    pap.delete_policy_revision(&policy.policy_id, policy.revision)
        .unwrap();
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(
        repo.get_binding(id).unwrap().status.phase,
        BindingStatus::PendingDelete
    );
    core.reconcile(id, &mut schedule).unwrap();
    assert!(repo.get_binding_state(id).unwrap().is_none());
}

#[test]
fn lua_rejects_a_retained_agentsight_selection_for_a_new_binding() {
    use asc_policy_types::{authoring::PolicySource, cedar::CedarPolicySource};

    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = automatic_file_service(repo.clone(), FilePolicyBackend::AgentSight);
    let file = r#"(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
        when { principal has agentType && principal.agentType == "qoder" }
        when { resource.path == "/work/data" };"#;
    let policy = pap
        .create_policy(
            "mixed file effects",
            &PolicySource::Cedar(CedarPolicySource {
                schema: asc_policy_cedar::schema::embedded_reference(),
                text: format!("forbid{file}\npermit{file}"),
            }),
        )
        .unwrap();
    pap.recover_scopes().unwrap();
    let saved = pap.list_scopes(10, 0).unwrap().items.pop().unwrap();
    drop(pap);

    let pap = automatic_file_service(repo.clone(), FilePolicyBackend::LuaLsm);
    pap.recover_scopes().unwrap();
    let diagnostics = pap
        .policy_details(&policy.policy_id, policy.revision)
        .unwrap()
        .automatic_diagnostics;
    assert!(diagnostics.iter().any(|row| {
        row.state == "failed"
            && row
                .reason
                .as_deref()
                .is_some_and(|reason| reason.contains("UNSUPPORTED_EFFECT"))
    }));
    assert_eq!(pap.get_scope(&saved.scope_id).unwrap(), saved);

    let seed: PreparedBinding = serde_json::from_value(fixture()["binding"].clone()).unwrap();
    let bindings = repo
        .sync_observed_scope_instances(
            &saved.scope_id,
            &[seed.scope.instance.process().unwrap().clone()],
            &BTreeMap::new(),
            repo.automatic_scope_generation(&saved.scope_id).unwrap(),
        )
        .unwrap();
    let [record] = bindings.as_slice() else {
        panic!("expected one new binding")
    };
    let binding = &record.binding.spec;
    let agentsight = route_plans(binding, FilePolicyBackend::AgentSight).unwrap();
    assert_eq!(
        agentsight[0].1.as_ref().unwrap().1[0].statement_id,
        "policy1"
    );
    assert_eq!(
        target_plans(binding, FilePolicyBackend::LuaLsm)
            .unwrap_err()
            .code,
        "LUA_LSM_INCOMPATIBLE_SELECTION"
    );
}

fn exhaust_file_cleanup_budget(
    core: &BindingReconciler,
    id: &asc_foundation_types::ResourceId,
    file: &Client,
    clock: &TestClock,
) {
    let mut schedule = AttemptSchedule::default();
    file.fail_delete.store(true, Ordering::SeqCst);
    assert_eq!(
        core.reconcile(id, &mut schedule).unwrap(),
        Disposition::RetryAt { at: 100 }
    );
    clock.0.store(100, Ordering::SeqCst);
    file.fail_delete.store(true, Ordering::SeqCst);
    assert!(matches!(
        core.reconcile(id, &mut schedule).unwrap(),
        Disposition::Failed { .. }
    ));
    let failed = file.repository.get_binding_state(id).unwrap().unwrap();
    assert_eq!(failed.binding.status.phase, BindingStatus::ApplyFailed);
    assert_eq!(failed.deployments.len(), 1);
    assert_eq!(
        failed.deployments[0].revision,
        file.binding.binding_revision
    );
}

fn file_policy(path: &str) -> PolicySource {
    PolicySource::Cedar(CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: format!(
            r#"forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
            when {{ principal has agentType && principal.agentType == "qoder" &&
                    principal has ownerUid && principal.ownerUid == 1000 }}
            when {{ resource.path == "{path}" && context.input.operation == SecCore::WriteOperation::"delete" }};"#
        ),
    })
}

fn file_reconciler(
    repo: &Arc<SqlitePolicyRepository>,
    binding: &PreparedBinding,
) -> (Arc<Client>, Arc<TestClock>, Arc<BindingReconciler>) {
    let calls = Arc::new(Mutex::new(Vec::new()));
    let file = client("agentsight", repo, binding, &calls);
    let clock = Arc::new(TestClock::default());
    let core = Arc::new(
        BindingReconciler::new(
            repo.clone(),
            Arc::new(|binding: &PreparedBinding| AgentSightTranslator.translate(binding)),
            BTreeMap::from([("agentsight".into(), factory(file.clone()))]),
            "agentsight".into(),
            clock.clone(),
            RetryPolicy {
                max_attempts: 2,
                base_delay_ms: 100,
                max_delay_ms: 100,
            },
        )
        .unwrap()
        .with_route_planner(|binding| route_plans(binding, FilePolicyBackend::AgentSight)),
    );
    (file, clock, core)
}

struct FileUpdate {
    repo: Arc<SqlitePolicyRepository>,
    pap: asc_pap::PapService<SqlitePolicyRepository>,
    binding: PreparedBinding,
    core: Arc<BindingReconciler>,
    file: Arc<Client>,
    clock: Arc<TestClock>,
}

impl FileUpdate {
    fn installed() -> Self {
        let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
        let backend = FilePolicyBackend::AgentSight;
        let pap = automatic_file_service(repo.clone(), backend);
        pap.create_policy("file", &file_policy("/work/data"))
            .unwrap();
        pap.recover_scopes().unwrap();
        let scope = pap.list_scopes(1, 0).unwrap().items.pop().unwrap();
        assert_eq!(scope.owner_uid, Some(1000));
        let seed: PreparedBinding = serde_json::from_value(fixture()["binding"].clone()).unwrap();
        let process = seed.scope.instance.process().unwrap().clone();
        let binding = repo
            .sync_observed_scope_instances(
                &scope.scope_id,
                std::slice::from_ref(&process),
                &BTreeMap::from([(process.clone(), 1000)]),
                repo.automatic_scope_generation(&scope.scope_id).unwrap(),
            )
            .unwrap()
            .remove(0)
            .binding
            .spec;
        let (file, clock, core) = file_reconciler(&repo, &binding);
        assert_eq!(
            core.reconcile(&binding.binding_id, &mut AttemptSchedule::default())
                .unwrap(),
            Disposition::Completed
        );

        Self {
            repo,
            pap,
            binding,
            core,
            file,
            clock,
        }
    }

    fn replace(&self) -> Revision {
        let revised = self
            .pap
            .update_policy(
                &self.binding.policy.policy_id,
                "file",
                &file_policy("/work/revised"),
            )
            .unwrap();
        self.pap.sweep_deleting_scopes().unwrap();
        revised.revision
    }

    fn observe(&self, uid: Option<u32>) -> Vec<BindingIntentReceipt> {
        let scope = &self.binding.scope;
        let uids = uid
            .map(|uid| (scope.instance.process().unwrap().clone(), uid))
            .into_iter()
            .collect();
        self.repo
            .sync_observed_scope_instances(
                &scope.scope_id,
                std::slice::from_ref(scope.instance.process().unwrap()),
                &uids,
                self.repo
                    .automatic_scope_generation(&scope.scope_id)
                    .unwrap(),
            )
            .unwrap()
    }

    fn wait_for_cleanup(&self) {
        use std::time::{Duration, Instant};
        let runtime = ReconciliationRuntime::start(
            self.repo.clone(),
            self.core.clone(),
            RuntimeConfig {
                workers: 1,
                tick_interval: Duration::from_millis(1),
                ..RuntimeConfig::default()
            },
        )
        .unwrap();
        let deadline = Instant::now() + Duration::from_secs(5);
        while self
            .repo
            .get_binding_state(&self.binding.binding_id)
            .unwrap()
            .is_some_and(|snapshot| !snapshot.deployments.is_empty())
        {
            assert!(
                Instant::now() < deadline,
                "old deployment was never withdrawn"
            );
            self.clock.0.fetch_add(30_000, Ordering::SeqCst);
            std::thread::sleep(Duration::from_millis(1));
        }
        runtime.shutdown().unwrap();
    }
}

#[test]
fn exhausted_file_cleanup_recovers_without_uid_and_waits_for_readmission() {
    let update = FileUpdate::installed();
    let id = &update.binding.binding_id;
    let revised = update.replace();
    let replacement = update.observe(None).remove(0).binding.spec;
    assert_eq!(&replacement.binding_id, id);
    assert_eq!(replacement.policy.revision, revised);
    exhaust_file_cleanup_budget(&update.core, id, &update.file, &update.clock);
    assert!(update.observe(None).is_empty());
    update.wait_for_cleanup();
    assert!(update.repo.get_binding_state(id).unwrap().is_none());
    assert_eq!(
        &*update.file.calls.lock().unwrap(),
        &[
            "agentsight:prepare",
            "agentsight:create",
            "agentsight:delete",
            "agentsight:delete",
            "agentsight:delete"
        ]
    );
    assert!(update.observe(None).is_empty());
    let readmitted = update.observe(Some(1000)).remove(0).binding;
    assert_eq!(readmitted.spec.policy.revision, revised);
    assert_eq!(readmitted.status.phase, BindingStatus::PendingApply);
}

#[test]
fn supported_file_update_withdraws_without_an_observation() {
    let update = FileUpdate::installed();
    let id = &update.binding.binding_id;
    update
        .pap
        .create_policy("sibling", &file_policy("/work/data"))
        .unwrap();
    update.pap.recover_scopes().unwrap();
    let sibling = update.observe(Some(1000)).remove(0).binding.spec;
    let (_, _, sibling_core) = file_reconciler(&update.repo, &sibling);
    assert_eq!(
        sibling_core
            .reconcile(&sibling.binding_id, &mut AttemptSchedule::default())
            .unwrap(),
        Disposition::Completed
    );
    let unchanged = update
        .repo
        .get_binding_state(&sibling.binding_id)
        .unwrap()
        .unwrap();
    let revised = update.replace();

    // A manual retry or a restart cannot replay the superseded pinned snapshot.
    assert!(
        update
            .repo
            .retry_scope(&sibling.scope.scope_id)
            .unwrap()
            .is_empty()
    );

    update.file.fail_delete.store(true, Ordering::SeqCst);
    update.wait_for_cleanup();
    let saved = update.repo.get_binding_state(id).unwrap().unwrap();
    assert!(saved.deployments.is_empty());
    assert_eq!(
        saved.binding.spec.policy.revision,
        update.binding.policy.revision
    );
    assert_eq!(saved.binding.status.phase, BindingStatus::ApplyFailed);
    assert_eq!(
        saved.binding.status.error.unwrap().code,
        Failure::FILE_REVISION_SUPERSEDED
    );
    assert_eq!(
        update
            .repo
            .get_binding_state(&sibling.binding_id)
            .unwrap()
            .unwrap(),
        unchanged
    );
    assert_eq!(
        &*update.file.calls.lock().unwrap(),
        &[
            "agentsight:prepare",
            "agentsight:create",
            "agentsight:delete",
            "agentsight:delete"
        ]
    );
    let admitted = update.observe(Some(1000)).remove(0).binding;
    assert_eq!(admitted.spec.policy.revision, revised);
    assert_eq!(&admitted.spec.binding_id, id);
    assert_eq!(admitted.status.phase, BindingStatus::PendingApply);
}

#[test]
fn restart_fences_a_ready_file_binding_from_before_revision_withdrawal() {
    use asc_policy_repository::{BindingStateWrite, WriteResult};
    let update = FileUpdate::installed();
    let id = &update.binding.binding_id;
    let serving = update.repo.get_binding_state(id).unwrap().unwrap();
    update.replace();
    let fenced = update.repo.get_binding_state(id).unwrap().unwrap();
    assert_eq!(
        fenced.binding.status.error.as_ref().unwrap().code,
        Failure::FILE_REVISION_SUPERSEDED
    );
    let old_status = BindingStateWrite::new(serving.clone());
    assert_eq!(
        update
            .repo
            .compare_exchange_binding_state(&serving, &old_status)
            .unwrap(),
        WriteResult::Conflict
    );

    // Recreate the state persisted by older daemons: the Scope advanced but the Binding did not.
    assert!(matches!(
        update
            .repo
            .compare_exchange_binding_state(&fenced, &old_status)
            .unwrap(),
        WriteResult::Applied(_)
    ));
    automatic_file_service(update.repo.clone(), FilePolicyBackend::AgentSight)
        .recover_scopes()
        .unwrap();
    update.wait_for_cleanup();
    let restored = update.repo.get_binding_state(id).unwrap().unwrap();
    assert_eq!(restored.binding.status, fenced.binding.status);
    assert!(restored.deployments.is_empty());
}

#[test]
fn queue_rejection_withdraws_only_old_file_targets_and_keeps_the_binding() {
    use asc_pap::{BindingReconcileEnqueuer, EnqueueError, PapError, ScopeBindingSink};
    struct FullQueue;
    impl BindingReconcileEnqueuer for FullQueue {
        fn check_ready(&self) -> Result<(), PapError> {
            Ok(())
        }
        fn enqueue(&self, _: &ResourceId) -> Result<(), EnqueueError> {
            Err(EnqueueError::Full)
        }
    }
    let update = FileUpdate::installed();
    let revised = update.replace();
    let scope = &update.binding.scope;
    let pap = automatic_file_service(update.repo.clone(), FilePolicyBackend::AgentSight)
        .with_reconcile_enqueuer(Arc::new(FullQueue));
    pap.sync_observed_instances(
        &scope.scope_id,
        std::slice::from_ref(scope.instance.process().unwrap()),
        &BTreeMap::new(),
        update
            .repo
            .automatic_scope_generation(&scope.scope_id)
            .unwrap(),
    )
    .unwrap();
    let id = &update.binding.binding_id;
    let failed = update.repo.get_binding_state(id).unwrap().unwrap();
    assert_eq!(failed.binding.spec.policy.revision, revised);
    assert_eq!(
        failed.binding.status.error.as_ref().unwrap().code,
        "RECONCILE_QUEUE_FULL"
    );
    assert_eq!(failed.deployments[0].presence, Presence::Present);
    update.wait_for_cleanup();
    let cleaned = update.repo.get_binding_state(id).unwrap().unwrap();
    assert_eq!(cleaned.binding, failed.binding);
    assert!(cleaned.deployments.is_empty());
    assert_eq!(
        &*update.file.calls.lock().unwrap(),
        &[
            "agentsight:prepare",
            "agentsight:create",
            "agentsight:delete"
        ]
    );
    assert!(update.observe(None).is_empty());
    let retry = update.observe(Some(1000)).remove(0).binding;
    assert_eq!(&retry.spec.binding_id, id);
    assert_eq!(retry.spec.policy.revision, revised);
    assert_eq!(retry.status.phase, BindingStatus::PendingApply);
}

#[test]
fn automatic_file_admission_uses_the_configured_backend_for_path_patterns() {
    use asc_policy_types::{authoring::PolicySource, cedar::CedarPolicySource};
    for (backend, with_rename) in [
        (FilePolicyBackend::AgentSight, false),
        (FilePolicyBackend::LuaLsm, false),
        (FilePolicyBackend::LuaLsm, true),
    ] {
        let operations = if with_rename {
            r#"context.input.operation == SecCore::WriteOperation::"delete" || context.input.operation == SecCore::WriteOperation::"rename""#
        } else {
            r#"context.input.operation == SecCore::WriteOperation::"delete""#
        };
        let source = PolicySource::Cedar(CedarPolicySource {
            schema: asc_policy_cedar::schema::embedded_reference(),
            text: format!(
                r#"forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
                when {{ principal has agentType && principal.agentType == "qoder" }}
                when {{ resource.path like "/work/*" && resource.path like "*.txt" }}
                when {{ {operations} }};"#
            ),
        });
        let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
        let pap = automatic_file_service(repo, backend);
        let saved = pap.create_policy("file patterns", &source).unwrap();
        pap.recover_scopes().unwrap();
        let diagnostics = pap
            .policy_details(&saved.policy_id, saved.revision)
            .unwrap()
            .automatic_diagnostics;
        let [diagnostic] = diagnostics.as_slice() else {
            panic!("expected one file decision: {diagnostics:?}")
        };
        let scopes = pap.list_scopes(10, 0).unwrap().items;
        if backend == FilePolicyBackend::AgentSight {
            assert_eq!(diagnostic.state, "failed");
            assert!(
                diagnostic
                    .reason
                    .as_deref()
                    .unwrap()
                    .contains("CEDAR_RULE_0_UNSUPPORTED_CONDITION"),
                "{diagnostic:?}"
            );
            assert!(scopes.is_empty());
            continue;
        }
        assert_eq!(diagnostic.state, "waitingForProcess");
        let [scope] = scopes.as_slice() else {
            panic!("expected one Lua-LSM scope")
        };
        let mut binding: PreparedBinding =
            serde_json::from_value(fixture()["binding"].clone()).unwrap();
        binding.policy = scope.policy_snapshots[0].clone();
        let plans = target_plans(&binding, backend).unwrap();
        let file: asc_lua_lsm_protocol::LuaLsmPlan =
            serde_json::from_slice(&plans[0].1.content).unwrap();
        assert_eq!(plans[0].0, LUA_LSM_ROUTE);
        assert_eq!(file.patterns[&0].len(), 2);
        assert!(file.policy.targets[0].protections.delete);
        if with_rename {
            let fragment = &binding.policy.deployment.unwrap().fragments["policy0"];
            assert!(!fragment.contains("rename"));
        }
    }
}

#[test]
fn mixed_file_pattern_is_owned_by_the_selected_backend() {
    let mut binding: PreparedBinding =
        serde_json::from_value(fixture()["binding"].clone()).unwrap();
    let asc_policy_types::authoring::PolicySource::Cedar(source) = &mut binding.policy.template
    else {
        unreachable!()
    };
    source.text = source.text.replace(
        r#"resource.path == "/work/data""#,
        r#"(resource.path like "/work/*" && resource.path like "*.txt")"#,
    );
    let plans = target_plans(&binding, FilePolicyBackend::LuaLsm).unwrap();
    let file: asc_lua_lsm_protocol::LuaLsmPlan =
        serde_json::from_slice(&plans[0].1.content).unwrap();
    assert_eq!(file.policy.targets[0].path, "/work");
    assert_eq!(
        file.patterns[&0]
            .iter()
            .map(|p| p.value.as_str())
            .collect::<Vec<_>>(),
        ["/work/*", "*.txt"]
    );
    assert!(file.policy.targets[0].protections.delete);
    let network: asc_gateway_plan::GatewayBindingPlan =
        serde_json::from_slice(&plans[1].1.content).unwrap();
    assert_eq!(
        serde_json::to_value(network.network).unwrap(),
        fixture()["expectedGatewayNetwork"]
    );
    assert_eq!(
        target_plans(&binding, FilePolicyBackend::AgentSight)
            .unwrap_err()
            .code,
        "CEDAR_RULE_1_UNSUPPORTED_CONDITION"
    );
}

#[test]
fn root_exit_cleans_up_mixed_lua_deployment() {
    use asc_policy_repository::{BindingStateWrite, Deployment};

    let (repository, binding) = setup(&source());
    assert!(binding.policy.uses_credentials());
    let original = repository
        .get_binding_state(&binding.binding_id)
        .unwrap()
        .unwrap();
    let mut ready = original.clone();
    ready.binding.status = BindingStatus::Ready.into();
    ready.deployments = [LUA_LSM_ROUTE, "gateway"]
        .into_iter()
        .map(|route| Deployment {
            target: TargetRef {
                route: route.into(),
                id: binding.binding_id.to_string(),
                cleanup: vec![1],
            },
            revision: binding.binding_revision,
            presence: Presence::Present,
            last_confirmed: Some(Presence::Present),
        })
        .collect();
    repository
        .compare_exchange_binding_state(&original, &BindingStateWrite::new(ready))
        .unwrap();
    let calls = Arc::new(Mutex::new(Vec::new()));
    let core = BindingReconciler::new(
        repository.clone(),
        Arc::new(|binding: &PreparedBinding| AgentSightTranslator.translate(binding)),
        BTreeMap::from([
            (
                LUA_LSM_ROUTE.into(),
                factory(client(LUA_LSM_ROUTE, &repository, &binding, &calls)),
            ),
            (
                "gateway".into(),
                factory(client("gateway", &repository, &binding, &calls)),
            ),
        ]),
        LUA_LSM_ROUTE.into(),
        Arc::new(TestClock::default()),
        RetryPolicy {
            max_attempts: 1,
            base_delay_ms: 1000,
            max_delay_ms: 1000,
        },
    )
    .unwrap();
    repository
        .sync_scope_instances(&binding.scope.scope_id, &[])
        .unwrap();
    assert_eq!(
        repository
            .get_binding_state(&binding.binding_id)
            .unwrap()
            .unwrap()
            .binding
            .status
            .phase,
        BindingStatus::PendingDelete
    );
    assert_eq!(
        core.reconcile(&binding.binding_id, &mut AttemptSchedule::default())
            .unwrap(),
        Disposition::Completed
    );
    assert_eq!(
        &*calls.lock().unwrap(),
        &["gateway:delete", "lua-lsm:delete"]
    );
    assert!(
        repository
            .get_binding_state(&binding.binding_id)
            .unwrap()
            .is_none()
    );
    assert_eq!(
        repository
            .get_scope(&binding.scope.scope_id)
            .unwrap()
            .status,
        ScopeStatus::Active
    );
}

#[test]
fn network_without_credentials_is_routed_and_rejected_before_target_mutation() {
    let (repository, binding) = setup(
        r#"permit(principal, action == SecCore::Action::"network.send", resource is SecCore::HttpEndpoint);"#,
    );
    assert!(!binding.policy.uses_credentials());
    let calls = Arc::new(Mutex::new(Vec::new()));
    let core = build_reconciler(
        repository.clone(),
        factory(client("agentsight", &repository, &binding, &calls)),
        Some(factory(client("gateway", &repository, &binding, &calls))),
        Arc::new(TestClock::default()),
        FilePolicyBackend::AgentSight,
    )
    .unwrap();
    core.reconcile(&binding.binding_id, &mut AttemptSchedule::default())
        .unwrap();
    let state = repository
        .get_binding_state(&binding.binding_id)
        .unwrap()
        .unwrap();
    assert_eq!(state.binding.status.phase, BindingStatus::ApplyFailed);
    assert_eq!(
        state.binding.status.error.as_ref().unwrap().code,
        "GATEWAY_UNSUPPORTED_NETWORK_POLICY"
    );
    assert!(state.deployments.is_empty());
    assert!(calls.lock().unwrap().is_empty());
}

#[test]
fn mixed_binding_requires_both_backends_and_retains_partial_cleanup_across_retry() {
    let (repository, binding) = setup(&source_with_file_permit());
    let calls = Arc::new(Mutex::new(Vec::new()));
    let file = client("agentsight", &repository, &binding, &calls);
    let gateway = client("gateway", &repository, &binding, &calls);
    gateway.fail_create.store(true, Ordering::SeqCst);
    let clock = Arc::new(TestClock::default());
    let planning_calls = Arc::new(AtomicU64::default());
    let count = planning_calls.clone();
    let core = build_reconciler(
        repository.clone(),
        factory(file.clone()),
        Some(factory(gateway)),
        clock.clone(),
        FilePolicyBackend::AgentSight,
    )
    .unwrap()
    .with_route_planner(move |binding| {
        count.fetch_add(1, Ordering::SeqCst);
        route_plans(binding, FilePolicyBackend::AgentSight)
    });
    let mut schedule = AttemptSchedule::default();
    assert!(matches!(
        core.reconcile(&binding.binding_id, &mut schedule).unwrap(),
        Disposition::RetryAt { .. }
    ));
    let state = repository
        .get_binding_state(&binding.binding_id)
        .unwrap()
        .unwrap();
    assert_eq!(state.binding.status.phase, BindingStatus::PendingApply);
    assert_eq!(state.deployments[0].presence, Presence::Present);
    assert_eq!(state.deployments[1].presence, Presence::Unknown);
    assert_eq!(
        planning_calls.load(Ordering::SeqCst),
        1,
        "one plan covers both routes"
    );
    clock.0.store(100_000, Ordering::SeqCst);
    assert_eq!(
        core.reconcile(&binding.binding_id, &mut schedule).unwrap(),
        Disposition::Completed
    );
    let ready = repository
        .get_binding_state(&binding.binding_id)
        .unwrap()
        .unwrap();
    assert_eq!(ready.binding.status.phase, BindingStatus::Ready);
    assert_eq!(ready.binding.spec, binding);
    let public = repository.get_binding(&binding.binding_id).unwrap();
    assert!(
        matches!(&public.status.deployments[0].translate, Some(asc_policy_types::binding::TranslateStatus::Partial {skipped}) if skipped.len() == 1 && skipped[0].statement_id == "policy2")
    );
    assert!(public.status.deployments.iter().all(|r| matches!(
        r.deploy,
        Some(asc_policy_types::binding::DeployStatus::Succeeded)
    )));
    assert_eq!(
        planning_calls.load(Ordering::SeqCst),
        2,
        "retry replans once"
    );
    assert!(
        ready
            .deployments
            .iter()
            .all(|d| d.presence == Presence::Present)
    );
    // Scope retirement owns both backend cleanup responsibilities, including failed deletes.
    repository
        .sync_scope_instances(&binding.scope.scope_id, &[])
        .unwrap();
    file.fail_delete.store(true, Ordering::SeqCst);
    assert!(matches!(
        core.reconcile(&binding.binding_id, &mut schedule).unwrap(),
        Disposition::RetryAt { .. }
    ));
    let deleting = repository
        .get_binding_state(&binding.binding_id)
        .unwrap()
        .unwrap();
    assert_eq!(deleting.binding.status.phase, BindingStatus::PendingDelete);
    assert_eq!(deleting.deployments.len(), 1);
    assert_eq!(deleting.deployments[0].target.route, "agentsight");
    assert!(calls.lock().unwrap().contains(&"gateway:delete".to_owned()));
    clock.0.store(200_000, Ordering::SeqCst);
    assert_eq!(
        core.reconcile(&binding.binding_id, &mut schedule).unwrap(),
        Disposition::Completed
    );
    assert!(
        repository
            .get_binding_state(&binding.binding_id)
            .unwrap()
            .is_none()
    );
    assert_eq!(
        planning_calls.load(Ordering::SeqCst),
        2,
        "cleanup uses persisted targets"
    );
}

#[test]
fn failed_file_deployment_still_attempts_gateway() {
    // The manual snapshot omits this automatic rule before numbering its skipped permit.
    let automatic = r#"forbid(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
        when { principal has agentType && principal.agentType == "qoder" && resource.path == "/auto" };"#;
    let (repository, binding) = setup(&format!("{automatic}{}", source_with_file_permit()));
    let calls = Arc::new(Mutex::new(Vec::new()));
    let file = client("agentsight", &repository, &binding, &calls);
    let gateway = client("gateway", &repository, &binding, &calls);
    file.fail_create.store(true, Ordering::SeqCst);
    let core = build_reconciler(
        repository.clone(),
        factory(file),
        Some(factory(gateway)),
        Arc::new(TestClock::default()),
        FilePolicyBackend::AgentSight,
    )
    .unwrap();
    assert!(matches!(
        core.reconcile(&binding.binding_id, &mut AttemptSchedule::default())
            .unwrap(),
        Disposition::RetryAt { .. }
    ));
    let state = repository
        .get_binding_state(&binding.binding_id)
        .unwrap()
        .unwrap();
    assert_eq!(state.binding.status.phase, BindingStatus::PendingApply);
    assert_eq!(state.deployments.len(), 2);
    assert_eq!(state.deployments[0].presence, Presence::Unknown);
    assert_eq!(state.deployments[1].presence, Presence::Present);
    assert!(calls.lock().unwrap().contains(&"gateway:create".to_owned()));
    let status = &state.binding.status.deployments;
    let Some(asc_policy_types::binding::TranslateStatus::Partial { skipped }) =
        &status[0].translate
    else {
        panic!("expected partial translation")
    };
    assert_eq!(skipped[0].statement_id, "policy2");
    assert!(matches!(
        status[0].deploy,
        Some(asc_policy_types::binding::DeployStatus::Unknown { error: Some(_) })
    ));
    assert!(matches!(
        status[1].deploy,
        Some(asc_policy_types::binding::DeployStatus::Succeeded)
    ));
}

#[test]
fn planner_error_is_normalized_before_the_route_status_is_saved() {
    let (repository, binding) = setup(&source());
    let core = build_reconciler(
        repository.clone(),
        factory(client("agentsight", &repository, &binding, &Arc::default())),
        None,
        Arc::new(TestClock::default()),
        FilePolicyBackend::AgentSight,
    )
    .unwrap()
    .with_route_planner(|_| {
        SqlitePolicyRepository::before_next_commit_for_test(|tx| {
            let code: String = tx
                .query_row(
                    "SELECT json_extract(deployments_json, '$.results[0].translate.error.code')
                     FROM bindings",
                    [],
                    |row| row.get(0),
                )
                .unwrap();
            assert_eq!(code, "RECONCILE_INTERNAL_ERROR");
        });
        let error = Failure {
            kind: FailureKind::Rejected,
            code: "unstructured planner diagnostic".into(),
        };
        Ok(vec![("agentsight".into(), Err(error))])
    });

    assert_eq!(
        core.reconcile(&binding.binding_id, &mut AttemptSchedule::default())
            .unwrap(),
        Disposition::Failed {
            error: Failure::new(FailureKind::Rejected, "RECONCILE_INTERNAL_ERROR")
        }
    );
}

#[test]
fn mixed_binding_isolates_translation_and_preparation_errors() {
    for unsupported_file in [false, true] {
        let source = if unsupported_file {
            source().replace(
                "resource.path == \"/work/data\"",
                "resource.path == \"/work/data\" && context.input.program == \"/bin/rm\"",
            )
        } else {
            source()
        };
        let (repository, binding) = setup(&source);
        let calls = Arc::new(Mutex::new(Vec::new()));
        let file = client("agentsight", &repository, &binding, &calls);
        let gateway = client("gateway", &repository, &binding, &calls);
        gateway
            .fail_prepare
            .store(!unsupported_file, Ordering::SeqCst);
        let core = build_reconciler(
            repository.clone(),
            factory(file),
            Some(factory(gateway)),
            Arc::new(TestClock::default()),
            FilePolicyBackend::AgentSight,
        )
        .unwrap();
        core.reconcile(&binding.binding_id, &mut AttemptSchedule::default())
            .unwrap();
        let state = repository
            .get_binding_state(&binding.binding_id)
            .unwrap()
            .unwrap();
        assert_ne!(state.binding.status.phase, BindingStatus::Ready);
        if unsupported_file {
            assert_eq!(
                state.binding.status.error.as_ref().unwrap().code,
                "CEDAR_RULE_1_UNSUPPORTED_CONDITION"
            );
        }
        assert_eq!(state.deployments.len(), 1);
        let applied = if unsupported_file {
            "gateway"
        } else {
            "agentsight"
        };
        assert_eq!(state.deployments[0].target.route, applied);
        let public = repository.get_binding(&binding.binding_id).unwrap();
        let details = &public.status.deployments;
        assert_eq!(details.len(), 2);
        if unsupported_file {
            assert!(matches!(
                details[0].translate,
                Some(asc_policy_types::binding::TranslateStatus::Failed { .. })
            ));
            assert!(details[0].deploy.is_none());
        } else {
            assert!(matches!(
                details[1].deploy,
                Some(asc_policy_types::binding::DeployStatus::Failed { .. })
            ));
        }
    }
}

#[test]
fn automatic_file_and_gateway_plans_use_only_their_selected_source_statements() {
    use asc_policy_types::policy::{DeploymentBackend, DeploymentSelection};
    let mut binding: PreparedBinding =
        serde_json::from_value(fixture()["binding"].clone()).unwrap();
    let asc_policy_types::authoring::PolicySource::Cedar(cedar) = &mut binding.policy.template
    else {
        panic!("fixture must contain Cedar");
    };
    cedar.schema = asc_policy_cedar::schema::embedded_reference();
    cedar.text = cedar.text.replace(
        "when {",
        r#"when { principal has agentType && principal.agentType == "qoder" &&"#,
    );
    cedar.text.push_str(
        r#"
        forbid(principal, action, resource is SecCore::HttpEndpoint)
        when { principal has agentType && principal.agentType == "qoder" &&
               resource.host == "private.example" };"#,
    );
    let selection = |backend, ids: &[&str]| {
        Some(DeploymentSelection {
            session_ids: std::collections::BTreeMap::new(),
            skipped: Vec::new(),
            fragments: std::collections::BTreeMap::new(),
            backend,
            statement_ids: ids.iter().map(|id| (*id).to_owned()).collect(),
        })
    };
    binding.policy.deployment = selection(DeploymentBackend::ActPlane, &["policy1"]);
    assert!(!binding.policy.uses_credentials());
    let plans = target_plans(&binding, FilePolicyBackend::AgentSight).unwrap();
    assert_eq!(plans.len(), 1);
    assert_eq!(plans[0].0, "agentsight");
    let file: asc_policy_translator_agentsight::AgentSightBindingPlan =
        serde_json::from_slice(&plans[0].1.content).unwrap();
    let protection: serde_json::Value = serde_json::from_str(&file.policy.content).unwrap();
    assert_eq!(protection, fixture()["expectedFileProtection"]);

    binding.policy.deployment = selection(DeploymentBackend::Gateway, &["policy0"]);
    let plans = target_plans(&binding, FilePolicyBackend::AgentSight).unwrap();
    assert_eq!(plans.len(), 1);
    assert_eq!(plans[0].0, "gateway");
    let network: asc_gateway_plan::GatewayBindingPlan =
        serde_json::from_slice(&plans[0].1.content).unwrap();
    assert_eq!(
        serde_json::to_value(network.network).unwrap(),
        fixture()["expectedGatewayNetwork"]
    );

    binding.policy.deployment = selection(DeploymentBackend::Gateway, &["policy0", "policy2"]);
    assert!(target_plans(&binding, FilePolicyBackend::AgentSight).is_err());

    let asc_policy_types::authoring::PolicySource::Cedar(cedar) = &mut binding.policy.template
    else {
        unreachable!()
    };
    cedar.text.push_str(r#"permit(principal, action == SecCore::Action::"file.read", resource is SecCore::File)
        when { principal has agentType && principal.agentType == "qoder" && resource.path == "/work/data" };"#);
    binding.policy.deployment = selection(DeploymentBackend::ActPlane, &["policy1", "policy3"]);
    let routes = route_plans(&binding, FilePolicyBackend::AgentSight).unwrap();
    let (_, skipped) = routes[0].1.as_ref().unwrap();
    assert_eq!(skipped[0].statement_id, "policy3");
}

fn target_plans(
    binding: &PreparedBinding,
    backend: FilePolicyBackend,
) -> Result<Vec<(String, TargetBindingPlan)>, Failure> {
    route_plans(binding, backend)?
        .into_iter()
        .map(|(route, result)| result.map(|(plan, _)| (route, plan)))
        .collect()
}
