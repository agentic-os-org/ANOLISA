//! Run via run.sh, first with the shipping schema, then with its additive extension.
use std::{collections::BTreeMap, sync::Arc};

use asc_daemon_protocol::authorization::{
    AgentPrincipal, CommandRequest, FileRight, OsAuthorizationContext, OsAuthorizationRequest,
    RuleEffect,
};
use asc_pap::{PapError, PapRepository, PapService, ScopeDiscovery, ScopeDiscoverySeed};
use asc_pdp_runtime::PdpRuntime;
use asc_policy_cedar::{
    deployment::DeploymentSelector,
    schema::embedded_reference,
    selection::{ValidatedPolicy, ValidatedStatement},
};
use asc_policy_repository_sqlite::SqlitePolicyRepository;
use asc_policy_translator_agentsight::{AgentSightBindingPlan, AgentSightTranslator};
use asc_policy_translator_lua_lsm::LuaLsmTranslator;
use asc_policy_types::{
    authoring::PolicySource,
    binding::PreparedBinding,
    cedar::CedarPolicySource,
    identifiers::{ResourceId, Revision},
    policy::CredentialBinding,
    scope::{PreparedScope, ProcessMatcher, ScopeSelector},
    target::TranslationOutcome,
};
use serde_json::{Value, json};

const BINDING: &str = include_str!(concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../crates/asc-policy-types/tests/fixtures/prepared-binding.json"
));
const SUBJECT: &str = r#"when { principal has agentType && principal.agentType == "qoder" }"#;
const OWNER_SUBJECT: &str = r#"when {
    principal has agentType && principal.agentType == "qoder" &&
    principal has ownerUid && principal.ownerUid == 1000
}"#;

fn process() -> ProcessMatcher {
    ProcessMatcher::Name {
        process_name: "qoder".into(),
    }
}

fn source(text: String) -> CedarPolicySource {
    CedarPolicySource {
        schema: embedded_reference(),
        text,
    }
}

fn fixture() -> PreparedBinding {
    serde_json::from_str(BINDING).unwrap()
}

fn file_rules(split: bool, subject: &str) -> String {
    let write = |expr: &str| {
        format!(
            r#"forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
        {subject} when {{ (resource.path == "/work/reports" || resource.path like "/work/reports/*") && ({expr}) }}
        unless {{ resource.path == "/work/reports/public" }};"#
        )
    };
    let read = |head: &str| {
        format!(
            r#"forbid(principal, action {head}, resource) {subject} when {{ resource.path == "/work/secret" }};"#
        )
    };
    let trash = |operations: &str| {
        format!(
            r#"forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
        {subject} when {{ resource.path == "/work/trash" && ({operations}) }};"#
        )
    };
    let delete = r#"context.input.operation == SecCore::WriteOperation::"delete""#;
    let archive = r#"context.input.operation == SecCore::WriteOperation::"archive""#;
    let known = r#"context.input.operation == SecCore::WriteOperation::"write""#;
    let foreign = r#"context.input.operation == SecCore::WriteOperation::"archive" &&
        (!(context.input.operation == SecCore::WriteOperation::"delete") && context.input has mode)"#;
    if split {
        [
            write(foreign),
            write(known),
            trash(archive),
            trash(delete),
            read(r#"== SecCore::Action::"file.audit""#),
            read(r#"== SecCore::Action::"file.read""#),
        ]
        .join("\n")
    } else {
        [
            write(&format!("({known}) || ({foreign})")),
            trash(r#"[SecCore::WriteOperation::"delete", SecCore::WriteOperation::"archive"].contains(context.input.operation)"#),
            read(r#"in [SecCore::Action::"file.audit", SecCore::Action::"file.read"]"#),
        ]
        .join("\n")
    }
}

#[test]
fn original_schema_rejects_future_values() {
    for (action, condition) in [
        ("file.audit", r#"resource.path == "/work/secret""#),
        (
            "file.write",
            r#"context.input.operation == SecCore::WriteOperation::"archive""#,
        ),
    ] {
        let policy = source(format!(
            r#"forbid(principal, action == SecCore::Action::"{action}", resource is SecCore::File) when {{ {condition} }};"#
        ));
        assert!(
            ValidatedPolicy::parse(&policy).is_err(),
            "{action}: {condition}"
        );
    }
}

#[test]
fn extended_sandbox_decisions() {
    const PERMITS: &str = r#"permit(principal,action == SecCore::Action::"process.spawn",resource);
        permit(principal is SecCore::Subject,action == SecCore::Action::"file.read",resource);
        permit(principal is SecCore::Subject,action == SecCore::Action::"file.write",resource);"#;
    for split in [false, true] {
        let source = source(format!("{PERMITS}\n{}", file_rules(split, SUBJECT)));
        let parsed = ValidatedPolicy::parse(&source).unwrap();
        let policy = fixture().policy;
        let statements: Vec<_> = parsed
            .statements
            .iter()
            .map(|rule| ValidatedStatement {
                policy_id: &policy.policy_id,
                revision: policy.revision,
                schema: &source.schema,
                rule,
            })
            .collect();
        let choices: Vec<_> = statements
            .iter()
            .map(asc_pdp_runtime::selection::select)
            .collect();
        let runtime = PdpRuntime::from_selected(
            "schema-extension".into(),
            statements.into_iter().zip(&choices),
        )
        .unwrap();
        for agent in ["qoder", "other"] {
            let permissions = json!({
                "version": 1,
                "filesystem": {
                    "default": "deny",
                    "rules": [
                        {"effect":"allow", "path":"/bin/test", "rights":["read"]},
                        {"effect":"allow", "path":"/work", "rights":["read","write"]}
                    ]
                },
                "network": {"mode":"off"},
                "execution": {"deny_paths":[]}
            });
            let context = OsAuthorizationContext {
                execution_id: "schema-test".into(),
                agent: AgentPrincipal {
                    agent_type: Some(agent.into()),
                },
                launch: CommandRequest {
                    program: "test".into(),
                    resolved_program: "/bin/test".into(),
                    args: Vec::new(),
                    cwd: "/work".into(),
                },
                requested_permissions: serde_json::from_value(permissions).unwrap(),
            };
            let request = OsAuthorizationRequest::new("schema-test".into(), context);
            let decision = runtime.evaluate(&request, 100).unwrap();
            let effective = decision.effective_permissions.expect("request may launch");
            let denied = |path, right| {
                effective.filesystem.rules.iter().any(|rule| {
                    rule.effect == RuleEffect::Deny
                        && rule.rights.contains(&right)
                        && rule.covers_path(path, true)
                })
            };
            assert_eq!(
                denied("/work/reports/q1", FileRight::Write),
                agent == "qoder"
            );
            assert_eq!(denied("/work/secret", FileRight::Read), agent == "qoder");
            assert!(!denied("/work/reports/public", FileRight::Write));
            assert!(!denied("/work/other", FileRight::Write));
            assert!(!denied("/work/secret", FileRight::Write));
            assert!(!denied("/work/trash", FileRight::Write));
            assert!(
                effective
                    .filesystem
                    .rules
                    .iter()
                    .any(|rule| rule.effect == RuleEffect::Allow
                        && rule.rights.contains(&FileRight::Write)
                        && rule.covers_path("/work/trash", true))
            );
        }
    }
}

struct Discovery;
impl ScopeDiscovery for Discovery {
    fn start(&self, _: &ScopeDiscoverySeed) -> Result<(), PapError> {
        Ok(())
    }
    fn stop(&self, _: &ResourceId) -> Result<(), PapError> {
        Ok(())
    }
}

fn automatic_scope(pap: &PapService<SqlitePolicyRepository>) -> PreparedScope {
    pap.recover_scopes().unwrap();
    let [scope]: [PreparedScope; 1] = pap
        .list_scopes(10, 0)
        .unwrap()
        .items
        .try_into()
        .expect("one published automatic scope");
    assert_eq!(
        scope.selector,
        ScopeSelector::Process { matcher: process() }
    );
    assert_eq!(scope.owner_uid, Some(1000));
    assert_eq!(pap.get_scope(&scope.scope_id).unwrap(), scope);
    scope
}

fn matching_binding(repo: &SqlitePolicyRepository, scope: &PreparedScope) -> PreparedBinding {
    let instance = fixture().scope.process;
    let generation = repo.automatic_scope_generation(&scope.scope_id).unwrap();
    let [receipt]: [asc_policy_repository::BindingIntentReceipt; 1] = repo
        .sync_observed_scope_instances(
            &scope.scope_id,
            std::slice::from_ref(&instance),
            &BTreeMap::from([(instance.clone(), 1000)]),
            generation,
        )
        .unwrap()
        .try_into()
        .expect("one Binding for the matching process");
    receipt.binding.spec
}

const AGENTSIGHT: &[DeploymentSelector] = &[asc_policy_translator_agentsight::selection::SELECTOR];
const LUA: &[DeploymentSelector] = &[asc_policy_translator_lua_lsm::SELECTOR];

fn automatic_service(
    repo: Arc<SqlitePolicyRepository>,
    selectors: &'static [DeploymentSelector],
) -> PapService<SqlitePolicyRepository> {
    PapService::new(repo)
        .with_scope_discovery(Arc::new(Discovery))
        .with_automatic_scopes(
            Ok(BTreeMap::from([("qoder".into(), process())])),
            selectors,
            || {},
        )
}

fn file_targets(binding: &PreparedBinding, lua: bool) -> Value {
    let outcome = if lua {
        LuaLsmTranslator::default().translate(binding).unwrap()
    } else {
        AgentSightTranslator.translate(binding).unwrap()
    };
    let TranslationOutcome::Translated(plan) = outcome else {
        panic!("expected translated file plan: {outcome:?}")
    };
    let policy: Value = if lua {
        serde_json::to_value(
            serde_json::from_slice::<asc_lua_lsm_protocol::LuaLsmPlan>(&plan.content)
                .unwrap()
                .policy,
        )
        .unwrap()
    } else {
        let plan: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
        serde_json::from_str(&plan.policy.content).unwrap()
    };
    policy["targets"].clone()
}

#[test]
fn extended_file_backend_plans() {
    let expected = json!([
        {"path":"/work/reports","kind":"directory_tree","protections":{"ordinary_write":true,"delete":false},
         "exclusions":[{"path":"/work/reports/public","kind":"exact_entry"}]},
        {"path":"/work/secret","kind":"exact_file","protections":{"ordinary_write":false,"delete":false,"read":true},"exclusions":[]},
        {"path":"/work/trash","kind":"exact_file","protections":{"ordinary_write":false,"delete":true},"exclusions":[]}
    ]);
    for split in [false, true] {
        for (selectors, lua) in [(AGENTSIGHT, false), (LUA, true)] {
            let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
            let pap = automatic_service(repo.clone(), selectors);
            pap.create_policy(
                "extension",
                &PolicySource::Cedar(source(file_rules(split, OWNER_SUBJECT))),
            )
            .unwrap();
            let binding = matching_binding(&repo, &automatic_scope(&pap));
            assert_eq!(
                file_targets(&binding, lua),
                expected,
                "split={split} lua={lua}"
            );
        }
    }
}

#[test]
fn extended_file_fragment_can_print_longer_than_the_authored_budget() {
    fn long_rule(count: usize) -> CedarPolicySource {
        let paths = (0..count)
            .map(|n| format!(r#"resource.path == "/data/{n:02}""#))
            .collect::<Vec<_>>()
            .join(" || ");
        source(format!(
            r#"forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
            {OWNER_SUBJECT} when {{ {paths} }}
            when {{ [SecCore::WriteOperation::"archive", SecCore::WriteOperation::"write"].contains(context.input.operation) }};"#
        ))
    }
    let expected: Vec<_> = (0..50)
        .map(|n| {
            json!({
                "path":format!("/data/{n:02}"), "kind":"exact_file",
                "protections":{"ordinary_write":true,"delete":false}, "exclusions":[]
            })
        })
        .collect();
    for (selectors, lua) in [(AGENTSIGHT, false), (LUA, true)] {
        let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
        let pap = automatic_service(repo.clone(), selectors);
        let original = PolicySource::Cedar(long_rule(50));
        pap.create_policy("long rule", &original).unwrap();
        let binding = matching_binding(&repo, &automatic_scope(&pap));
        assert_eq!(binding.policy.template, original);
        let selection = binding.policy.deployment.as_ref().unwrap();
        let fragment = &selection.fragments["policy0"];
        assert!(
            asc_policy_cedar::check_source_budget(fragment)
                .unwrap_err()
                .to_string()
                .contains("512 tokens")
        );
        assert_eq!(file_targets(&binding, lua), json!(expected));
        let error = pap
            .create_policy("over budget", &PolicySource::Cedar(long_rule(60)))
            .unwrap_err();
        assert!(error.to_string().contains("512 tokens"), "{error}");
    }
}

// The compiler validates every candidate before SQLite publishes the automatic transfer.
// Registration uses a synthetic pair and does not access a credential file.
struct Gateway(Arc<SqlitePolicyRepository>);

impl asc_pap::CredentialRegistration for Gateway {
    fn register(&self, source: &CedarPolicySource) -> Result<Vec<CredentialBinding>, PapError> {
        Ok(asc_policy_cedar::http::registrations(source)?
            .into_iter()
            .map(|r| CredentialBinding {
                rule_id: r.rule_id,
                pair_id: "github".into(),
            })
            .collect())
    }
}

impl asc_pap::ScopeExecution for Gateway {
    fn publish_automatic(
        &self,
        updates: &asc_pap::ScopePublication,
        sources: &[(ResourceId, Revision)],
    ) -> Result<(), PapError> {
        for update in updates.values() {
            if let Some(scope) = &update.candidate {
                self.validate(scope)?;
            }
        }
        self.0.replace_automatic_scopes(updates, sources)
    }
    fn validate(&self, scope: &PreparedScope) -> Result<(), PapError> {
        asc_gateway_plan::compile_scope(scope)
            .map(|_| ())
            .map_err(|error| PapError::InvalidCedar(error.to_string()))
    }
    fn prepare(&self, scope: &PreparedScope) -> Result<(), PapError> {
        self.validate(scope)
    }
    fn restore(&self, scope: &PreparedScope) -> Result<(), PapError> {
        self.validate(scope)
    }
    fn revoke(&self, _: &PreparedScope) -> Result<(), PapError> {
        Ok(())
    }
    fn release(&self, _: &ResourceId) -> Result<(), PapError> {
        Ok(())
    }
}

fn gateway_grants(split: bool) -> PolicySource {
    let grant = |id: &str, methods: &str| {
        format!(
            r#"@id("{id}") @modify("inject_credential")
        @real_token_file("/secure/real") @fake_token_file("/secure/fake")
        @inject_header("Authorization") @inject_format("auto") @response_rewrite("true")
        permit(principal, action == SecCore::Action::"network.send", resource is SecCore::HttpEndpoint)
        {OWNER_SUBJECT}
        when {{ resource.host == "api.github.com" && context.input.scheme == "https" &&
                {methods} && context.input.path like "/v1/*" }};"#
        )
    };
    let grants = if split {
        [
            grant("b-get", r#"context.input.method == "GET""#),
            grant("a-options", r#"context.input.method == "OPTIONS""#),
        ]
        .join("\n")
    } else {
        grant(
            "b-get",
            r#"["GET", "OPTIONS"].contains(context.input.method)"#,
        )
    };
    PolicySource::Cedar(source(format!("{grants}\n{}", file_rules(split, ""))))
}

fn restriction(method: &str) -> PolicySource {
    PolicySource::Cedar(source(format!(
        r#"forbid(principal, action == SecCore::Action::"network.send", resource is SecCore::HttpEndpoint)
        when {{ context.input.method == "{method}" }};"#
    )))
}

fn gateway_service(repo: Arc<SqlitePolicyRepository>) -> PapService<SqlitePolicyRepository> {
    let gateway = Arc::new(Gateway(repo.clone()));
    automatic_service(repo, &[asc_gateway_plan::selection::SELECTOR])
        .with_credential_registration(gateway.clone())
        .with_scope_execution(gateway)
}

fn binding_plan(binding: &PreparedBinding) -> asc_gateway_plan::Plan {
    let PolicySource::Cedar(source) = &binding.policy.template else {
        unreachable!()
    };
    let network = asc_policy_cedar::deployment::selected_pst(
        source,
        binding.policy.deployment.as_ref().unwrap(),
    )
    .unwrap();
    asc_gateway_plan::compile_binding(asc_gateway_plan::GatewayBindingView {
        source: asc_gateway_plan::GatewayBindingSource::from_binding(binding),
        schema: &source.schema,
        credential_bindings: &binding.policy.credential_bindings,
        network: &network,
    })
    .unwrap()
    .network
}

#[test]
fn extended_gateway_routes() {
    for split in [false, true] {
        let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
        let pap = gateway_service(repo.clone());
        let grant = pap
            .create_policy("http extension", &gateway_grants(split))
            .unwrap();
        pap.create_policy("disjoint guard", &restriction("OPTIONS"))
            .unwrap();
        let mut scope = automatic_scope(&pap);
        assert_eq!(scope.policy_snapshots.len(), 1);
        assert_eq!(scope.policy_snapshots[0].policy_id, grant.policy_id);
        let mut binding = matching_binding(&repo, &scope);
        assert_eq!(binding.policy.policy_id, grant.policy_id);
        assert_eq!(pap.list_bindings(10, 0).unwrap().total, 1);
        let compiled = asc_gateway_plan::compile_scope(&scope).unwrap();
        let deployed = binding_plan(&binding);
        assert_eq!(compiled, deployed);
        let [rule] = compiled.rules.as_slice() else {
            panic!("expected one GET route")
        };
        assert_eq!(rule.source.rule_index, usize::from(split));
        assert_eq!(rule.source.policy_id, grant.policy_id);
        assert_eq!(rule.source.policy_revision, grant.revision);
        assert_eq!(rule.matcher.credential_id.as_str(), "github");
        assert_eq!(rule.matcher.host, "api.github.com");
        assert_eq!(rule.matcher.scheme, asc_gateway_plan::Scheme::Https);
        assert_eq!(rule.matcher.methods, [asc_gateway_plan::Method::Get]);
        let path = rule.matcher.path.as_ref().unwrap();
        assert_eq!((path.kind.as_str(), path.value.as_str()), ("like", "/v1/*"));
        assert_eq!(rule.header, "Authorization");
        assert!(rule.response_rewrite);
        scope.policy_snapshots[0].credential_bindings.reverse();
        binding.policy.credential_bindings.reverse();
        assert_eq!(asc_gateway_plan::compile_scope(&scope).unwrap(), compiled);
        assert_eq!(binding_plan(&binding), deployed);
        for (name, plan) in [("scope", compiled), ("binding", deployed)] {
            std::fs::write(
                std::path::Path::new(&std::env::var_os("PEP_TEST_PLANS").expect("run via run.sh"))
                    .join(format!("{name}-{split}.json")),
                plan.to_json(),
            )
            .unwrap();
        }
    }
}

#[test]
fn extended_overlapping_guard_in_another_policy_rejects_the_candidate() {
    let repo = Arc::new(SqlitePolicyRepository::temporary().unwrap());
    let pap = gateway_service(repo);
    let grant = pap
        .create_policy("GET grant", &gateway_grants(false))
        .unwrap();
    pap.create_policy("overlapping guard", &restriction("GET"))
        .unwrap();
    pap.recover_scopes().unwrap();
    let details = pap
        .policy_details(&grant.policy_id, grant.revision)
        .unwrap();
    assert!(details.automatic_diagnostics.iter().any(|row| {
        row.state == "failed"
            && row
                .reason
                .as_deref()
                .is_some_and(|reason| reason.contains("credential rules require permit"))
    }));
    assert_eq!(pap.list_scopes(10, 0).unwrap().total, 0);
    assert_eq!(pap.list_bindings(10, 0).unwrap().total, 0);
}
