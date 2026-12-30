use asc_lua_lsm_protocol::LuaLsmPlan;
use asc_policy_cedar::selection::{SelectedStatement, ValidatedPolicy, ValidatedStatement};
use asc_policy_translator_lua_lsm::{LuaLsmTranslator, SELECTOR};
use asc_policy_types::{
    authoring::PolicySource, binding::PreparedBinding, cedar::CedarPolicySource,
    policy::DeploymentSelection, target::TranslationOutcome,
};

#[test]
fn direct_translation_replays_the_same_fragment_as_the_daemon() {
    let mut binding: PreparedBinding = serde_json::from_str(include_str!(
        "../../asc-policy-types/tests/fixtures/prepared-binding.json"
    ))
    .unwrap();
    let source = CedarPolicySource {
        schema: asc_policy_cedar::schema::embedded_reference(),
        text: r#"forbid(principal, action == SecCore::Action::"file.write", resource is SecCore::File)
            when { principal has agentType && principal.agentType == "qoder" }
            when { resource.path == "/work/data" && [SecCore::WriteOperation::"rename", SecCore::WriteOperation::"write"].contains(context.input.operation) };"#.into(),
    };
    let parsed = ValidatedPolicy::parse(&source).unwrap();
    let selection = (SELECTOR.select)(&ValidatedStatement {
        policy_id: &binding.policy.policy_id,
        revision: binding.policy.revision,
        schema: &source.schema,
        rule: &parsed.statements[0],
    });
    let SelectedStatement::Fragment { cedar, .. } = selection.selected else {
        panic!("expected a write fragment")
    };
    let id = selection.source.statement_id;
    let pinned = DeploymentSelection {
        session_ids: std::collections::BTreeMap::new(),
        backend: SELECTOR.backend,
        statement_ids: [id.clone()].into(),
        fragments: [(id, cedar)].into(),
        skipped: Vec::new(),
    };
    let files = asc_policy_cedar::deployment::selected_pst(&source, &pinned).unwrap();
    binding.policy.template = PolicySource::Cedar(source);
    binding.policy.deployment = Some(pinned);
    let translator = LuaLsmTranslator::default();
    let outcome = translator.translate(&binding).unwrap();
    assert_eq!(
        outcome,
        translator.translate_cedar_pst(&binding, &files).unwrap()
    );
    let TranslationOutcome::Translated(plan) = outcome else {
        panic!("expected a Lua file plan")
    };
    let plan: LuaLsmPlan = serde_json::from_slice(&plan.content).unwrap();
    let [target] = plan.policy.targets.as_slice() else {
        panic!("expected one target")
    };
    assert_eq!(target.path, "/work/data");
    assert!(target.protections.ordinary_write && !target.protections.delete);
}
