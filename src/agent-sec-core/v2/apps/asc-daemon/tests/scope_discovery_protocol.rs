use std::sync::Arc;

use asc_daemon::ScopeDiscoveryRegistry;
use asc_daemon_core::{PeerCredentials, PrincipalPolicy, PrincipalRole};
use asc_daemon_handler::DaemonDispatcher;
use asc_daemon_protocol::{DaemonRequest, RequestId};
use asc_pap::PapService;
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use serde_json::{Value, json};

struct Role(PrincipalRole);
impl PrincipalPolicy for Role {
    fn role_for(&self, _peer: PeerCredentials) -> PrincipalRole {
        self.0
    }
}

#[test]
fn published_policy_starts_and_retires_automatic_discovery() {
    let repository = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = PapService::new(repository);
    let registry = Arc::new(ScopeDiscoveryRegistry::new(Arc::new(pap.clone())));
    let pap = pap
        .with_scope_discovery(registry.clone())
        .with_automatic_scopes(
            Ok(std::collections::BTreeMap::from([(
                "example".into(),
                asc_policy_types::scope::ProcessMatcher::Name {
                    process_name: "scope-test".into(),
                },
            )])),
            &[asc_policy_translator_agentsight::selection::SELECTOR],
            || {},
        );
    let dispatcher = DaemonDispatcher::new(
        pap.clone(),
        Arc::new(Role(PrincipalRole::PolicyAdministrator)),
        asc_daemon::scan_application(
            asc_action_runtime::testing::discarding_finalizer(),
            Arc::new(asc_capability_pii_scan::PiiRuleSet::builtin().unwrap()),
        ),
    );
    let send = |method: &str, params: Value| {
        serde_json::to_value(dispatcher.handle(
            RequestId::new("scope-test".to_owned()).unwrap(),
            PeerCredentials::new(1000, 1000, 42),
            DaemonRequest {
                method: method.to_owned(),
                params,
                trace_context: None,
                compatibility: None,
            },
        ))
        .unwrap()
    };
    assert_eq!(
        send("agent.probes.create", json!({}))["error"]["code"],
        "unknown_method"
    );
    let source = json!({"language":"cedar","content":{
        "schema":{"schemaId":"seccore.system","revision":3},
        "text":r#"forbid(principal is SecCore::Subject, action == SecCore::Action::"file.read", resource is SecCore::File) when { principal has agentType && principal.agentType == "example" } when { resource.path == "/protected" };"#
    }});
    let policy = send(
        "policy.templates.create",
        json!({"policyName":"protect","template":source}),
    )["result"]
        .clone();
    pap.sweep_deleting_scopes().unwrap();
    let scopes = send("policy.scopes.list", json!({}));
    let scope = &scopes["result"]["items"][0];
    assert_eq!(scope["selector"]["match"]["processName"], "scope-test");
    assert_eq!(scope["policySnapshots"][0]["policyId"], policy["policyId"]);
    let id = json!({"id":scope["scopeId"]});
    assert_eq!(send("policy.scopes.get", id.clone())["result"], *scope);
    let deleted = send(
        "policy.templates.delete",
        json!({"id":policy["policyId"],"revision":1}),
    );
    assert!(deleted.get("result").is_some(), "{deleted}");
    pap.sweep_deleting_scopes().unwrap();
    assert_eq!(send("policy.scopes.get", id)["error"]["code"], "not_found");
    registry.shutdown().unwrap();
}
