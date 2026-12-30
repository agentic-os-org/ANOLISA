use std::collections::{BTreeMap, BTreeSet};
use std::sync::Arc;

use asc_daemon_core::scope_discovery::{
    ProcessFingerprint, ProcessObservation, ScopeDiscoveryState,
};
use asc_foundation_types::ResourceId;
use asc_pap::{PapError, PapRepository, PapService, ScopeDiscovery, ScopeDiscoverySeed};
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use asc_policy_types::process_discovery::ProcessIdentity;
use asc_policy_types::scope::{ProcessMatcher, ScopeSelector};

#[test]
fn single_matcher_replaces_both_defaults() {
    let mappings = super::resolve(serde_json::json!({
        "cosh": {"processName": "cosh-core"},
        "other": {"cmdlineArg": "/opt/other"}
    }))
    .unwrap();
    assert_eq!(
        mappings,
        [
            (
                "cosh".into(),
                ProcessMatcher::Name {
                    process_name: "cosh-core".into()
                }
            ),
            (
                "other".into(),
                ProcessMatcher::CmdlineArg {
                    cmdline_arg: "/opt/other".into()
                }
            ),
        ]
    );
    assert!(
        super::resolve(serde_json::json!({"cosh": {"processName": "abcdefghijklmnop"}})).is_err()
    );
}

// Supply deterministic observations instead of scanning the host's processes.
struct Discovery;
impl ScopeDiscovery for Discovery {
    fn start(&self, _: &ScopeDiscoverySeed) -> Result<(), PapError> {
        Ok(())
    }

    fn stop(&self, _: &ResourceId) -> Result<(), PapError> {
        Ok(())
    }
}

fn observation(pid: u32, name: &str) -> ProcessObservation {
    ProcessObservation {
        identity: ProcessIdentity {
            boot_id: "boot".into(),
            pid_namespace: "pid:[1]".into(),
            pid,
            start_time: 42,
        },
        fingerprint: ProcessFingerprint {
            executable: format!("/bin/{name}").into(),
            process_name: name.into(),
            device: 1,
            inode: u64::from(pid),
            uid: Some(1000),
            arguments: Vec::new(),
        },
    }
}

#[test]
fn builtin_cosh_deploys_once_per_interactive_process() {
    let dir = tempfile::tempdir().unwrap();
    let mut mappings = super::load(&dir.path().join("agent-types.json")).unwrap();
    assert_eq!(mappings.len(), 2);
    // Repeated selectors must not duplicate skipped statements or bindings.
    mappings.push(mappings[0].clone());
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = PapService::new(repo.clone())
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(mappings),
            &[asc_policy_translator_agentsight::selection::SELECTOR],
            || {},
        );
    let source = serde_json::from_value(serde_json::json!({"language":"cedar","content":{
        "schema":{"schemaId":"seccore.system","revision":3},
        "text":r#"forbid(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { principal has agentType && principal.agentType == "cosh" }
            when { resource.path == "/protected" };
            permit(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { principal has agentType && principal.agentType == "cosh" }
            when { resource.path == "/allowed" };"#
    }})).unwrap();
    pap.create_policy("protect", &source).unwrap();
    pap.recover_scopes().unwrap();
    let scopes = pap.list_scopes(10, 0).unwrap().items;
    assert_eq!(scopes.len(), 2);
    let mut selected = BTreeMap::new();
    for scope in scopes {
        let selection = scope.policy_snapshots[0].deployment.as_ref().unwrap();
        assert_eq!(selection.skipped.len(), 1);
        let ScopeSelector::Process {
            matcher: ProcessMatcher::Name { process_name },
        } = &scope.selector
        else {
            panic!("expected a process name");
        };
        let mut state = ScopeDiscoveryState::for_scope(scope.clone()).unwrap();
        state.reconcile(
            vec![
                observation(31, "cosh"),
                observation(32, "cosh-shell"),
                observation(33, "cosh-core"),
            ],
            &BTreeSet::from([31, 32, 33]),
            true,
        );
        let instances: Vec<_> = state.instances().cloned().collect();
        assert_eq!(instances.len(), 1);
        selected.insert(process_name.clone(), instances[0].pid);
        let generation = repo.automatic_scope_generation(&scope.scope_id).unwrap();
        for _ in 0..2 {
            repo.sync_observed_scope_instances(
                &scope.scope_id,
                &instances,
                &BTreeMap::new(),
                generation,
            )
            .unwrap();
        }
    }
    assert_eq!(
        selected,
        BTreeMap::from([("cosh".into(), 31), ("cosh-shell".into(), 32)])
    );
    assert_eq!(pap.list_bindings(10, 0).unwrap().total, 2);
}
