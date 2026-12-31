#[cfg(test)]
include!(concat!(
    env!("CARGO_MANIFEST_DIR"),
    "/../../fixtures/policy.rs"
));

use asc_policy_translator_agentsight::{
    ACTPLANE_POLICY_MEDIA_TYPE, AGENTSIGHT_BINDING_PLAN_FORMAT,
    AGENTSIGHT_BINDING_PLAN_SCHEMA_VERSION, AgentSightBindingPlan, AgentSightScopePlan,
    AgentSightTranslator,
};
use asc_policy_types::Validate;
use asc_policy_types::authoring::{Action, Effect, Resource};
use asc_policy_types::binding::PreparedBinding;
use asc_policy_types::scope::ScopeSelector;
use asc_policy_types::target::TranslationOutcome;

const COMPLETE_BINDING_FIXTURE: &str =
    include_str!("../../asc-policy-types/tests/fixtures/prepared-binding.json");
const AGENTSIGHT_BINDING_PLAN_FIXTURE: &str = include_str!(
    "../../../fixtures/adapters/agentsight/prevent-file-deletion/agentsight-binding-plan.json"
);

fn complete_binding_fixture() -> PreparedBinding {
    serde_json::from_str(COMPLETE_BINDING_FIXTURE).unwrap()
}

fn native_template(
    source: &mut asc_policy_types::authoring::PolicySource,
) -> &mut asc_policy_types::authoring::PolicyTemplate {
    let asc_policy_types::authoring::PolicySource::SecCore(template) = source else {
        panic!("expected native test policy");
    };
    template
}

fn binding_with_files(files: Vec<String>) -> PreparedBinding {
    let mut binding = complete_binding_fixture();
    binding.policy.template = file_policy(files);
    binding
}

#[test]
fn complete_binding_translates_to_the_frozen_agentsight_output() {
    let fixture_json: serde_json::Value = serde_json::from_str(COMPLETE_BINDING_FIXTURE).unwrap();
    let binding = complete_binding_fixture();

    binding.validate().unwrap();
    assert_eq!(serde_json::to_value(&binding).unwrap(), fixture_json);

    let outcome = AgentSightTranslator.translate(&binding).unwrap();
    let TranslationOutcome::Translated(plan) = outcome else {
        panic!("expected translated target plan");
    };

    let decoded_plan: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
    let expected_plan: serde_json::Value =
        serde_json::from_str(AGENTSIGHT_BINDING_PLAN_FIXTURE).unwrap();
    assert_eq!(serde_json::to_value(&decoded_plan).unwrap(), expected_plan);
    assert_eq!(
        decoded_plan.schema_version,
        AGENTSIGHT_BINDING_PLAN_SCHEMA_VERSION
    );
    assert_eq!(decoded_plan.policy.media_type, ACTPLANE_POLICY_MEDIA_TYPE);
    assert_eq!(
        decoded_plan.policy.content,
        concat!(
            "source AGENT = exec \"**\"\n",
            "rule agentseccore-unlink-0000:\n",
            "  block unlink file \"/etc/agent/config.yaml\" if AGENT\n",
            "  because \"AgentSecCore file deletion policy\"\n",
            "rule agentseccore-unlink-0001:\n",
            "  block unlink file \"/workspace/important/**\" if AGENT\n",
            "  because \"AgentSecCore file deletion policy\"\n",
        )
    );
    assert_eq!(
        decoded_plan.scope,
        AgentSightScopePlan::ProcessTree {
            root_pid: 4242,
            process: complete_binding_fixture()
                .scope
                .instance
                .process()
                .unwrap()
                .clone()
        }
    );
    assert_eq!(plan.format, AGENTSIGHT_BINDING_PLAN_FORMAT);
}

#[test]
fn translation_is_deterministic_for_the_complete_binding() {
    let binding = complete_binding_fixture();
    let first = AgentSightTranslator.translate(&binding).unwrap();
    let second = AgentSightTranslator.translate(&binding).unwrap();
    assert_eq!(first, second);
}

#[test]
fn source_preserves_assignment_and_pinned_instance() {
    let binding = complete_binding_fixture();
    let TranslationOutcome::Translated(plan) = AgentSightTranslator.translate(&binding).unwrap()
    else {
        panic!("expected plan")
    };
    let decoded: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
    assert_eq!(decoded.source.scope_id, binding.scope.scope_id);
    assert_eq!(decoded.source.binding_revision, binding.binding_revision);
    let value: serde_json::Value = serde_json::from_slice(&plan.content).unwrap();
    assert!(value["source"].get("scopeRevision").is_none());
    assert_eq!(
        value["scope"]["process"],
        serde_json::to_value(binding.scope.instance.process().unwrap()).unwrap()
    );
}

#[test]
fn container_deletion_compiles_the_whole_native_policy_to_structured_targets() {
    use asc_agentsight_protocol::{
        FILE_PROTECTION_POLICY_MEDIA_TYPE, FileProtectionPolicy, FileProtectionTargetKind,
    };
    use asc_policy_types::binding::{BindingInstance, CgroupHierarchy, CgroupIdentity};

    let mut binding = complete_binding_fixture();
    let instance = CgroupIdentity {
        boot_id: binding.scope.instance.process().unwrap().boot_id.clone(),
        attributes: asc_policy_types::binding::CgroupAttributes::Kubernetes {
            container_name: "agent".into(),
            container_id: format!("containerd://{}", "e".repeat(64)),
            pod_uid: "10000000-0000-4000-8000-000000000099".into(),
        },
        hierarchy: CgroupHierarchy::MemoryV1,
        cgroup_id: u64::MAX,
    };
    binding.scope.selector = ScopeSelector::KubernetesContainerCgroup {
        pod_uid: "10000000-0000-4000-8000-000000000099".into(),
        container_name: "agent".into(),
    };
    binding.scope.instance = BindingInstance::Cgroup(instance.clone());
    let TranslationOutcome::Translated(plan) = AgentSightTranslator.translate(&binding).unwrap()
    else {
        panic!("expected a container plan");
    };
    let plan: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
    assert_eq!(plan.schema_version, 3);
    assert_eq!(plan.scope, AgentSightScopePlan::Cgroup { instance });
    assert_eq!(plan.policy.media_type, FILE_PROTECTION_POLICY_MEDIA_TYPE);
    let policy: FileProtectionPolicy = serde_json::from_str(&plan.policy.content).unwrap();
    assert_eq!(policy.targets.len(), 2);
    assert_eq!(policy.targets[0].path, "/etc/agent/config.yaml");
    assert_eq!(policy.targets[0].kind, FileProtectionTargetKind::ExactFile);
    assert_eq!(policy.targets[1].path, "/workspace/important");
    assert_eq!(
        policy.targets[1].kind,
        FileProtectionTargetKind::DirectoryTree
    );
    assert!(policy.targets.iter().all(|t| t.protections.delete
        && !t.protections.read
        && !t.protections.ordinary_write
        && t.exclusions.is_empty()));

    binding.policy.template = file_policy(vec!["/valid".into(), "/unbounded/*.key".into()]);
    let TranslationOutcome::Rejected(error) = AgentSightTranslator.translate(&binding).unwrap()
    else {
        panic!("one invalid target must reject the whole policy");
    };
    assert_eq!(error.code, "RULE_1_UNSUPPORTED_ACTPLANE_GLOB");
}

#[test]
fn process_cannot_impersonate_a_cgroup() {
    let mut binding = complete_binding_fixture();
    binding.scope.selector = ScopeSelector::CgroupId { cgroup_id: 42 };

    let outcome = AgentSightTranslator.translate(&binding).unwrap();
    let TranslationOutcome::Rejected(rejection) = outcome else {
        panic!("unsupported Scope must not produce a target plan");
    };
    assert_eq!(rejection.code, "INVALID_BINDING");
}

#[test]
fn invalid_rules_produce_no_plan() {
    for template in [
        file_policy(vec![]),
        file_policy(vec!["/invalid/../path".into()]),
    ] {
        let mut binding = complete_binding_fixture();
        binding.policy.template = template;
        let TranslationOutcome::Rejected(rejection) =
            AgentSightTranslator.translate(&binding).unwrap()
        else {
            panic!("invalid template must not produce a plan");
        };
        assert_eq!(rejection.code, "INVALID_BINDING");
    }
}

#[test]
fn unsupported_rule_rejects_the_entire_policy_with_its_position() {
    for (effect, action, code) in [
        (Effect::Allow, Action::Write, "RULE_1_UNSUPPORTED_EFFECT"),
        (
            Effect::RequireConfirmation,
            Action::Write,
            "RULE_1_UNSUPPORTED_EFFECT",
        ),
        (Effect::Block, Action::Read, "RULE_1_UNSUPPORTED_ACTION"),
    ] {
        let mut binding = complete_binding_fixture();
        let rule = &mut native_template(&mut binding.policy.template).rules[1];
        rule.effect = effect;
        rule.action = action;
        if action == Action::Read {
            rule.condition = None;
        }
        binding.validate().unwrap();
        let TranslationOutcome::Rejected(rejection) =
            AgentSightTranslator.translate(&binding).unwrap()
        else {
            panic!("must not produce a partial plan");
        };
        assert_eq!(rejection.code, code);
        assert_eq!(
            asc_policy_types::target::Failure::new(
                asc_policy_types::target::FailureKind::Rejected,
                &rejection.code
            )
            .code,
            code
        );
    }
}

#[test]
fn explanations_are_preserved_and_cannot_inject_dsl() {
    let mut binding = binding_with_files(vec!["/same".into(), "/same".into()]);
    native_template(&mut binding.policy.template).rules[0].because = Some("保护配置文件".into());
    native_template(&mut binding.policy.template).rules[1].because =
        Some("Independent reason".into());
    let TranslationOutcome::Translated(plan) = AgentSightTranslator.translate(&binding).unwrap()
    else {
        panic!("expected a complete plan");
    };
    let plan: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
    assert_eq!(plan.policy.content.matches("block unlink").count(), 2);
    assert!(plan.policy.content.contains("保护配置文件"));
    assert!(plan.policy.content.contains("Independent reason"));
    for reason in ["bad\"reason", "bad\\reason", "bad\nreason"] {
        native_template(&mut binding.policy.template).rules[1].because = Some(reason.into());
        binding.validate().unwrap();
        assert_eq!(
            AgentSightTranslator.translate(&binding).unwrap(),
            TranslationOutcome::Rejected(asc_policy_types::target::TranslationRejection {
                code: "RULE_1_UNSUPPORTED_ACTPLANE_REASON".into()
            })
        );
    }
}

#[test]
fn target_pattern_rejections_preserve_input_validation_and_dsl_limits() {
    for (paths, code) in [
        (
            vec!["/workspace/bad\"name".into()],
            "UNSUPPORTED_ACTPLANE_PATTERN",
        ),
        (
            vec!["/workspace/bad\\name".into()],
            "UNSUPPORTED_ACTPLANE_PATTERN",
        ),
        (
            vec!["/workspace/bad\nrule".into()],
            "UNSUPPORTED_ACTPLANE_PATTERN",
        ),
        (
            vec!["/workspace/file?.txt".into()],
            "UNSUPPORTED_ACTPLANE_GLOB",
        ),
        (vec!["/a/*/b".into()], "UNSUPPORTED_ACTPLANE_GLOB"),
        (vec!["/workspace/*".into()], "UNSUPPORTED_ACTPLANE_GLOB"),
        (
            vec!["/workspace/prefix*".into()],
            "UNSUPPORTED_ACTPLANE_GLOB",
        ),
        (
            vec![format!("/{}", "e".repeat(63))],
            "ACTPLANE_PATTERN_LIMIT_EXCEEDED",
        ),
        (
            vec![format!("/{}aaa", "界".repeat(20))],
            "ACTPLANE_PATTERN_LIMIT_EXCEEDED",
        ),
        (
            vec![format!("/{}/**", "g".repeat(62))],
            "ACTPLANE_PATTERN_LIMIT_EXCEEDED",
        ),
        (
            (0..129).map(|n| format!("/file-{n}")).collect(),
            "ACTPLANE_RULE_LIMIT_EXCEEDED",
        ),
    ] {
        let binding = binding_with_files(paths);
        binding.validate().unwrap();
        let TranslationOutcome::Rejected(rejection) =
            AgentSightTranslator.translate(&binding).unwrap()
        else {
            panic!("unsupported pattern must not produce a target plan");
        };
        assert_eq!(
            rejection.code,
            if code == "ACTPLANE_RULE_LIMIT_EXCEEDED" {
                code.to_owned()
            } else {
                format!("RULE_0_{code}")
            }
        );
    }
}

#[test]
fn supported_patterns_at_the_actplane_limits_are_translated() {
    for paths in [
        vec!["/".into(), "/**".into()],
        vec![format!("/{}", "e".repeat(62))],
        vec![format!("/{}aa", "界".repeat(20))],
        vec![format!("/{}/**", "g".repeat(61))],
        (0..128).map(|n| format!("/file-{n}")).collect(),
    ] {
        let binding = binding_with_files(paths);
        binding.validate().unwrap();
        assert!(matches!(
            AgentSightTranslator.translate(&binding).unwrap(),
            TranslationOutcome::Translated(_)
        ));
    }
}

#[test]
fn rule_order_is_preserved_and_changed_rules_change_the_plan() {
    let original = complete_binding_fixture();
    let expected = AgentSightTranslator.translate(&original).unwrap();
    let mut reversed = original.clone();
    native_template(&mut reversed.policy.template)
        .rules
        .reverse();
    assert_ne!(AgentSightTranslator.translate(&reversed).unwrap(), expected);
    let TranslationOutcome::Translated(plan) = AgentSightTranslator.translate(&reversed).unwrap()
    else {
        panic!("expected plan");
    };
    let decoded: AgentSightBindingPlan = serde_json::from_slice(&plan.content).unwrap();
    let Resource::File { path } = &native_template(&mut reversed.policy.template).rules[0].target
    else {
        panic!("expected file target");
    };
    assert!(decoded.policy.content.starts_with(&format!(
        "source AGENT = exec \"**\"\nrule agentseccore-unlink-0000:\n  block unlink file \"{path}\""
    )));
    assert_ne!(
        AgentSightTranslator
            .translate(&binding_with_files(vec!["/new-policy".into()]))
            .unwrap(),
        expected
    );
}

#[test]
fn cedar_unconstrained_operations_are_rejected_without_a_partial_plan() {
    let mut binding = complete_binding_fixture();
    binding.policy.template = serde_json::from_value(serde_json::json!({
        "language":"cedar", "content":{
            "schema":{"schemaId":"seccore.system","revision":3},
            "text":"forbid(principal, action == SecCore::Action::\"file.write\", resource);"
        }
    }))
    .unwrap();
    let TranslationOutcome::Rejected(rejection) = AgentSightTranslator.translate(&binding).unwrap()
    else {
        panic!("unconstrained operations must not produce a partial plan");
    };
    assert_eq!(rejection.code, "CEDAR_RULE_0_UNSUPPORTED_OPERATION");
}

#[test]
fn broader_writes_logical_predicates_and_history_never_lower_to_unconditional_unlink() {
    for (condition, history, code) in [
        (
            serde_json::Value::Null,
            serde_json::Value::Null,
            "RULE_1_UNSUPPORTED_CONDITION",
        ),
        (
            serde_json::json!({"or":[{"operation":{"eq":"delete"}}]}),
            serde_json::Value::Null,
            "RULE_1_UNSUPPORTED_CONDITION",
        ),
        (
            serde_json::json!({"operation":{"eq":"delete"}}),
            serde_json::json!({"category":"file","action":"read","target":{"type":"file","path":"/secret"}}),
            "RULE_1_UNSUPPORTED_HISTORY",
        ),
    ] {
        let mut wire = serde_json::to_value(complete_binding_fixture()).unwrap();
        wire["policy"]["template"]["rules"][1]["where"] = condition;
        wire["policy"]["template"]["rules"][1]["previous"] = history;
        let binding: PreparedBinding = serde_json::from_value(wire).unwrap();
        binding.validate().unwrap();
        let TranslationOutcome::Rejected(rejection) =
            AgentSightTranslator.translate(&binding).unwrap()
        else {
            panic!("unsupported predicate must not disappear during translation")
        };
        assert_eq!(rejection.code, code);
    }
}
