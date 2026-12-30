//! A projected file rule no longer carries its session. Only the pinned Binding may supply it.

use asc_agentsight_protocol::FileProtectionPolicy;
use asc_policy_cedar::{
    deployment::selected_pst,
    schema::embedded_reference,
    selection::{SelectedStatement, ValidatedPolicy, ValidatedStatement},
};
use asc_policy_translator_agentsight::{
    AgentSightBindingPlan, AgentSightScopePlan, AgentSightTranslator, selection::SELECTOR,
};
use asc_policy_types::{
    authoring::PolicySource,
    binding::{
        BindingInstance, CgroupAttributes, CgroupHierarchy, CgroupIdentity, PreparedBinding,
    },
    cedar::CedarPolicySource,
    policy::{DeploymentBackend, DeploymentSelection},
    scope::ScopeSelector,
    target::TranslationOutcome,
};

fn binding(session: Option<&str>) -> PreparedBinding {
    let mut binding: PreparedBinding = serde_json::from_str(include_str!(
        "../../asc-policy-types/tests/fixtures/prepared-binding.json"
    ))
    .unwrap();
    let source = CedarPolicySource {
        schema: embedded_reference(),
        text: r#"
            forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { principal has cgroupId && principal.cgroupId == "42" && resource.path == "/base" };
            forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.write", resource is SecCore::File)
            when { principal has cgroupId && principal.cgroupId == "42" &&
                   principal has sessionId && principal.sessionId == "A" && resource.path == "/one" }
            when { [SecCore::WriteOperation::"write", SecCore::WriteOperation::"rename"].contains(context.input.operation) };
            forbid(principal is SecCore::Cgroup, action == SecCore::Action::"file.read", resource is SecCore::File)
            when { principal has cgroupId && principal.cgroupId == "42" &&
                   principal has sessionId && principal.sessionId == "a" && resource.path == "/two" };
        "#.into(),
    };
    let validated = ValidatedPolicy::parse(&source).unwrap();
    let selection = (SELECTOR.select)(&ValidatedStatement {
        policy_id: &binding.policy.policy_id,
        revision: binding.policy.revision,
        schema: &source.schema,
        rule: &validated.statements[1],
    });
    let SelectedStatement::Fragment { cedar, .. } = selection.selected else {
        panic!("expected a partial write rule");
    };
    binding.policy.template = PolicySource::Cedar(source);
    binding.policy.deployment = Some(DeploymentSelection {
        backend: DeploymentBackend::ActPlane,
        statement_ids: ["policy0", "policy1", "policy2"].map(String::from).into(),
        session_ids: [
            ("policy1".into(), "A".into()),
            ("policy2".into(), "a".into()),
        ]
        .into(),
        fragments: [(selection.source.statement_id, cedar)].into(),
        skipped: Vec::new(),
    });
    binding.policy = binding.policy.for_session(session).unwrap();
    binding.scope.selector = ScopeSelector::CgroupId { cgroup_id: 42 };
    binding.scope.instance = BindingInstance::Cgroup(CgroupIdentity {
        boot_id: binding.scope.instance.process().unwrap().boot_id.clone(),
        attributes: CgroupAttributes::Host {},
        hierarchy: CgroupHierarchy::UnifiedV2,
        cgroup_id: 42,
    });
    binding.scope.session_id = session.map(String::from);
    binding
}

fn projection(binding: &PreparedBinding) -> cedar_policy::pst::PolicySet {
    let PolicySource::Cedar(source) = &binding.policy.template else {
        unreachable!()
    };
    selected_pst(source, binding.policy.deployment.as_ref().unwrap()).unwrap()
}

#[test]
fn one_plan_contains_only_its_own_session_or_baseline_rules() {
    for (session, path) in [(None, "/base"), (Some("A"), "/one"), (Some("a"), "/two")] {
        let binding = binding(session);
        let outcome = AgentSightTranslator.translate(&binding).unwrap();
        assert_eq!(
            outcome,
            AgentSightTranslator
                .translate_cedar_pst(&binding, &projection(&binding))
                .unwrap()
        );
        let TranslationOutcome::Translated(plan) = outcome else {
            panic!("expected a complete plan for {session:?}");
        };
        let plan: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
        let BindingInstance::Cgroup(instance) = binding.scope.instance else {
            unreachable!()
        };
        assert_eq!(plan.source.binding_id, binding.binding_id);
        assert_eq!(plan.source.scope_id, binding.scope.scope_id);
        assert_eq!(plan.source.policy_revision, binding.policy.revision);
        if let Some(id) = session {
            assert_eq!(plan.schema_version, 4);
            assert_eq!(
                plan.scope,
                AgentSightScopePlan::Session {
                    instance,
                    session_id: id.into()
                }
            );
            assert_eq!(serde_json::to_value(&plan.scope).unwrap()["sessionId"], id);
        } else {
            assert_eq!(plan.schema_version, 3);
            assert_eq!(plan.scope, AgentSightScopePlan::Cgroup { instance });
        }
        let policy: FileProtectionPolicy = serde_json::from_str(&plan.policy.content).unwrap();
        assert_eq!(policy.targets.len(), 1);
        assert_eq!(policy.targets[0].path, path);
        assert_eq!(
            policy.targets[0].protections.ordinary_write,
            session == Some("A")
        );
    }
}

#[test]
fn same_session_in_another_cgroup_cannot_use_this_projection() {
    let mut other = binding(Some("A"));
    other.scope.selector = ScopeSelector::CgroupId { cgroup_id: 43 };
    let BindingInstance::Cgroup(instance) = &mut other.scope.instance else {
        unreachable!()
    };
    instance.cgroup_id = 43;
    assert!(matches!(
        AgentSightTranslator.translate(&other).unwrap(),
        TranslationOutcome::Rejected(_)
    ));
}

#[test]
fn missing_or_forged_session_cannot_install_a_residual_as_a_baseline() {
    let original = binding(Some("A"));
    let files = projection(&original);
    for target in [None, Some("a")] {
        let other = binding(target);
        assert!(matches!(
            AgentSightTranslator
                .translate_cedar_pst(&other, &files)
                .unwrap(),
            TranslationOutcome::Rejected(_)
        ));
        let mut damaged = original.clone();
        damaged.scope.session_id = target.map(String::from);
        assert!(matches!(
            AgentSightTranslator.translate(&damaged).unwrap(),
            TranslationOutcome::Rejected(_)
        ));
        // Even consistent Binding and selection metadata must agree with the source.
        damaged.policy.deployment.as_mut().unwrap().session_ids = target
            .map(|id| ("policy1".into(), id.into()))
            .into_iter()
            .collect();
        for result in [
            AgentSightTranslator.translate(&damaged),
            AgentSightTranslator.translate_cedar_pst(&damaged, &files),
        ] {
            assert!(matches!(result.unwrap(), TranslationOutcome::Rejected(_)));
        }
    }
}

#[test]
fn group_checks_the_full_identity_and_counts_distinct_targets_after_merging() {
    let base = binding(None);
    let mut other = base.clone();
    let BindingInstance::Cgroup(instance) = &mut other.scope.instance else {
        unreachable!()
    };
    instance.hierarchy = CgroupHierarchy::MemoryV1;
    for invalid in [binding(Some("A")), other] {
        assert!(matches!(
            AgentSightTranslator.translate_group(&base, &[base.clone(), invalid]).unwrap(),
            TranslationOutcome::Rejected(e) if e.code == "INVALID_CGROUP_MEMBER"
        ));
    }
    let mut sources: Vec<_> = (0..64)
        .map(|i| {
            let mut source = base.clone();
            let PolicySource::Cedar(cedar) = &mut source.policy.template else {
                unreachable!()
            };
            cedar.text = cedar.text.replace("/base", &format!("/path-{i}"));
            source
        })
        .collect();
    sources.push(sources[0].clone());
    let TranslationOutcome::Translated(plan) = AgentSightTranslator
        .translate_group(&base, &sources)
        .unwrap()
    else {
        panic!("duplicate targets should merge")
    };
    let plan: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
    let policy: FileProtectionPolicy = serde_json::from_str(&plan.policy.content).unwrap();
    assert_eq!(policy.targets.len(), 64);
    sources.push(base.clone());
    assert!(matches!(
        AgentSightTranslator.translate_group(&base, &sources).unwrap(),
        TranslationOutcome::Rejected(e) if e.code == "TARGET_LIMIT_EXCEEDED"
    ));
}
