//! Deterministic Binding translation with native DSL and Cedar file-protection paths.

use std::fmt::Write as _;

use asc_agentsight_protocol::{
    FILE_PROTECTION_POLICY_VERSION, FileProtectionPolicy, FileProtectionTarget,
    FileProtectionTargetKind, FileProtectionTopologyMode, FileProtections,
};
use asc_policy_cedar::file_protection::FileRule;
use asc_policy_types::Validate;
use asc_policy_types::authoring::{
    Action, Category, Comparison, Condition, Effect, PolicySource, Resource, Scalar, Value,
};
use asc_policy_types::binding::BindingScope;
use asc_policy_types::binding::PreparedBinding;
use asc_policy_types::target::{
    AdapterFault, TargetBindingPlan, TranslationOutcome, TranslationRejection,
};

use crate::plan::{
    ACTPLANE_POLICY_MEDIA_TYPE, AGENTSIGHT_BINDING_PLAN_FORMAT,
    AGENTSIGHT_BINDING_PLAN_SCHEMA_VERSION, AGENTSIGHT_CGROUP_BINDING_PLAN_SCHEMA_VERSION,
    AGENTSIGHT_SESSION_BINDING_PLAN_SCHEMA_VERSION, AgentSightBindingPlan, AgentSightPolicyPlan,
    AgentSightScopePlan, AgentSightSourceBinding, FILE_PROTECTION_POLICY_MEDIA_TYPE,
};

// ActPlane's PAT=64 kernel ABI reserves one byte for the trailing NUL.
const ACTPLANE_MAX_LOWERED_PATTERN_BYTES: usize = 63;
const ACTPLANE_MAX_RULES: usize = 128;
const DSL_REASON: &str = "AgentSecCore file deletion policy";

/// Pure `AgentSight` Translator for native deletion and Cedar deletion/write/read constraints.
#[derive(Debug, Default, Clone, Copy)]
pub struct AgentSightTranslator;

impl AgentSightTranslator {
    /// Translates one complete immutable Binding without persistence or I/O.
    ///
    /// # Errors
    /// Returns an internal translation fault. A deterministic semantic mismatch is
    /// represented by [`TranslationOutcome::Rejected`].
    pub fn translate(&self, binding: &PreparedBinding) -> Result<TranslationOutcome, AdapterFault> {
        Self::translate_binding(binding, None)
    }

    /// Translates a file PST view already validated and projected from this Binding's source.
    ///
    /// The composition caller must supply the view of this exact immutable snapshot.
    /// Cgroup projections are checked against the pinned source because a residual
    /// file expression no longer contains its original session constraint.
    ///
    /// # Errors
    /// Returns an internal fault; unsupported target semantics return a rejected outcome.
    pub fn translate_cedar_pst(
        &self,
        binding: &PreparedBinding,
        syntax: &cedar_policy::pst::PolicySet,
    ) -> Result<TranslationOutcome, AdapterFault> {
        Self::translate_binding(binding, Some(syntax))
    }

    /// Compile each source in its own Cedar namespace. Only compatible file
    /// targets may share protection bits. Nothing is sent on a conflict.
    /// # Errors
    /// Returns an internal serialization failure or a deterministic rejection.
    pub fn translate_group(
        &self,
        group: &PreparedBinding,
        sources: &[PreparedBinding],
    ) -> Result<TranslationOutcome, AdapterFault> {
        if sources.is_empty()
            || !group.scope.selector.is_cgroup()
            || group.scope.validate().is_err()
        {
            return Ok(rejected("INVALID_CGROUP_GROUP"));
        }
        let scope = match translate_scope(&group.scope) {
            Ok(scope) => scope,
            Err(error) => return Ok(TranslationOutcome::Rejected(error)),
        };
        let mut skipped = Vec::new();
        let mut targets = Vec::new();
        for source in sources {
            if source.scope.instance != group.scope.instance
                || source.scope.session_id != group.scope.session_id
                || source.validate().is_err()
            {
                return Ok(rejected("INVALID_CGROUP_MEMBER"));
            }
            if let Some(selection) = &source.policy.deployment {
                skipped.extend_from_slice(&selection.skipped);
            }
            let files = match compile_files(source, None, &mut skipped) {
                Ok(files) => files,
                Err(error) => return Ok(TranslationOutcome::Rejected(error)),
            };
            // Preserve the original target order on single-source replay.
            // The client's saved digest includes native rule ordering.
            if sources.len() == 1 {
                return match structured_plan(&files) {
                    Ok(plan) => Self::encode(group, scope, plan, skipped),
                    Err(error) => Ok(TranslationOutcome::Rejected(error)),
                };
            }
            for target in files.targets {
                if let Err(code) = asc_policy_cedar::file_protection::merge(&mut targets, target) {
                    return Ok(rejected(code));
                }
            }
        }
        targets.sort_by(|left, right| left.path.cmp(&right.path));
        let policy = FileProtectionPolicy {
            version: FILE_PROTECTION_POLICY_VERSION,
            topology_mode: FileProtectionTopologyMode::StaticAtApply,
            targets,
        };
        match structured_plan(&policy) {
            Ok(plan) => Self::encode(group, scope, plan, skipped),
            Err(error) => Ok(TranslationOutcome::Rejected(error)),
        }
    }

    fn translate_binding(
        binding: &PreparedBinding,
        syntax: Option<&cedar_policy::pst::PolicySet>,
    ) -> Result<TranslationOutcome, AdapterFault> {
        if binding.validate().is_err() {
            return Ok(rejected("INVALID_BINDING"));
        }

        let scope = match translate_scope(&binding.scope) {
            Ok(scope) => scope,
            Err(rejection) => return Ok(TranslationOutcome::Rejected(rejection)),
        };
        let mut skipped = binding
            .policy
            .deployment
            .as_ref()
            .map(|selection| selection.skipped.clone())
            .unwrap_or_default();
        let policy = match compile_policy(binding, syntax, &mut skipped) {
            Ok(policy_dsl) => policy_dsl,
            Err(rejection) => return Ok(TranslationOutcome::Rejected(rejection)),
        };

        Self::encode(binding, scope, policy, skipped)
    }

    fn encode(
        binding: &PreparedBinding,
        scope: AgentSightScopePlan,
        policy: AgentSightPolicyPlan,
        skipped: Vec<asc_policy_types::binding::SkippedStatement>,
    ) -> Result<TranslationOutcome, AdapterFault> {
        let target_plan = AgentSightBindingPlan {
            schema_version: match scope {
                AgentSightScopePlan::ProcessTree { .. } => AGENTSIGHT_BINDING_PLAN_SCHEMA_VERSION,
                AgentSightScopePlan::Cgroup { .. } => AGENTSIGHT_CGROUP_BINDING_PLAN_SCHEMA_VERSION,
                AgentSightScopePlan::Session { .. } => {
                    AGENTSIGHT_SESSION_BINDING_PLAN_SCHEMA_VERSION
                }
            },
            source: AgentSightSourceBinding {
                binding_id: binding.binding_id.clone(),
                binding_revision: binding.binding_revision,
                policy_id: binding.policy.policy_id.clone(),
                policy_revision: binding.policy.revision,
                scope_id: binding.scope.scope_id.clone(),
            },
            policy,
            scope,
        };
        let content =
            serde_json::to_vec(&target_plan).map_err(|_| fault("ADAPTER_SERIALIZATION_FAILED"))?;
        let plan = TargetBindingPlan {
            format: AGENTSIGHT_BINDING_PLAN_FORMAT.to_owned(),
            content,
        };
        Ok(if skipped.is_empty() {
            TranslationOutcome::Translated(plan)
        } else {
            TranslationOutcome::Partial(plan, skipped)
        })
    }
}

fn translate_scope(scope: &BindingScope) -> Result<AgentSightScopePlan, TranslationRejection> {
    let process = match &scope.instance {
        asc_policy_types::binding::BindingInstance::Cgroup(instance) => {
            let instance = instance.clone();
            return Ok(match &scope.session_id {
                Some(session_id) => AgentSightScopePlan::Session {
                    instance,
                    session_id: session_id.clone(),
                },
                None => AgentSightScopePlan::Cgroup { instance },
            });
        }
        asc_policy_types::binding::BindingInstance::Process(process) => process,
    };
    let pid = process.pid;
    let root_pid = i32::try_from(pid).map_err(|_| rejection("UNSUPPORTED_SCOPE_PID_RANGE"))?;
    Ok(AgentSightScopePlan::ProcessTree {
        root_pid,
        process: process.clone(),
    })
}

fn compile_policy(
    binding: &PreparedBinding,
    syntax: Option<&cedar_policy::pst::PolicySet>,
    skipped: &mut Vec<asc_policy_types::binding::SkippedStatement>,
) -> Result<AgentSightPolicyPlan, TranslationRejection> {
    if let PolicySource::SecCore(template) = &binding.policy.template
        && !binding.scope.selector.is_cgroup()
    {
        if syntax.is_some() {
            return Err(rejection("INVALID_CEDAR_POLICY"));
        }
        return Ok(AgentSightPolicyPlan {
            media_type: ACTPLANE_POLICY_MEDIA_TYPE.into(),
            content: compile_native(template)?,
        });
    }
    structured_plan(&compile_files(binding, syntax, skipped)?)
}

fn compile_files(
    binding: &PreparedBinding,
    syntax: Option<&cedar_policy::pst::PolicySet>,
    skipped: &mut Vec<asc_policy_types::binding::SkippedStatement>,
) -> Result<FileProtectionPolicy, TranslationRejection> {
    match &binding.policy.template {
        PolicySource::Cedar(source) => {
            let mut files = if let Some(syntax) = syntax
                && !binding.scope.selector.is_cgroup()
            {
                syntax.clone()
            } else if let Some(selected) = &binding.policy.deployment {
                if selected.backend != asc_policy_types::policy::DeploymentBackend::ActPlane {
                    return Err(rejection("INVALID_DEPLOYMENT_BACKEND"));
                }
                if binding.scope.selector.is_cgroup() {
                    asc_policy_cedar::deployment::selected_cgroup_pst(
                        source,
                        selected,
                        &binding.scope.selector,
                    )
                } else {
                    asc_policy_cedar::deployment::selected_pst(source, selected)
                }
                .map_err(|_| rejection("INVALID_CEDAR_POLICY"))?
            } else {
                let syntax =
                    asc_policy_cedar::pst(source).map_err(|_| rejection("INVALID_CEDAR_POLICY"))?;
                asc_policy_cedar::project_pst(&syntax, asc_policy_cedar::PolicyDomain::File)
                    .ok_or_else(|| rejection("CEDAR_EMPTY_EFFECTIVE_POLICY"))?
            };
            if binding.scope.selector.is_cgroup() && syntax.is_some_and(|view| view != &files) {
                return Err(rejection("INVALID_CEDAR_POLICY"));
            }
            files.policies = files
                .policies
                .into_iter()
                .filter(|(id, policy)| {
                    if policy.body().effect == cedar_policy::pst::Effect::Permit {
                        skipped.push(asc_policy_types::binding::SkippedStatement {
                            statement_id: id.to_string(),
                            code: crate::selection::UNSUPPORTED_EFFECT.into(),
                            session_id: binding.scope.session_id.clone(),
                        });
                        false
                    } else {
                        true
                    }
                })
                .collect();
            let (policy, _) =
                asc_policy_cedar::file_protection::translate_pst(&files, cedar_target)?;
            Ok(policy)
        }
        PolicySource::SecCore(template) if syntax.is_none() => container_deletion_plan(template),
        PolicySource::SecCore(_) => Err(rejection("INVALID_CEDAR_POLICY")),
    }
}

pub(super) fn cedar_target(rule: &FileRule) -> Result<Option<FileProtectionTarget>, &'static str> {
    if !rule.patterns.is_empty() {
        return Err("UNSUPPORTED_CONDITION");
    }
    let range = rule.range.as_ref().ok_or("UNBOUNDED_PATH_SCOPE")?;
    let target = rule.target(range)?;
    if let Some(target) = &target
        && std::iter::once(&target.path)
            .chain(target.exclusions.iter().map(|e| &e.path))
            .any(|path| path.contains(['*', '?', '[', ']', '{', '}', '\\']))
    {
        return Err("UNSUPPORTED_PATH");
    }
    Ok(target)
}

fn structured_plan(
    policy: &FileProtectionPolicy,
) -> Result<AgentSightPolicyPlan, TranslationRejection> {
    Ok(AgentSightPolicyPlan {
        media_type: FILE_PROTECTION_POLICY_MEDIA_TYPE.into(),
        content: serde_json::to_string(policy)
            .map_err(|_| rejection("POLICY_SERIALIZATION_FAILED"))?,
    })
}

fn deletion_pattern(
    index: usize,
    rule: &asc_policy_types::authoring::Rule,
) -> Result<&str, TranslationRejection> {
    let reject = |code| rejection(&format!("RULE_{index}_{code}"));
    if rule.effect != Effect::Block {
        return Err(reject("UNSUPPORTED_EFFECT"));
    }
    if rule.category != Category::File || rule.action != Action::Write {
        return Err(reject("UNSUPPORTED_ACTION"));
    }
    if rule.previous.is_some() {
        return Err(reject("UNSUPPORTED_HISTORY"));
    }
    if !matches!(&rule.condition, Some(Condition::Operation(Comparison::Eq(Value::Scalar(Scalar::String(operation))))) if operation == "delete")
    {
        return Err(reject("UNSUPPORTED_CONDITION"));
    }
    let Resource::File { path: pattern } = &rule.target else {
        return Err(rejection(&format!("RULE_{index}_UNSUPPORTED_TARGET")));
    };
    if !actplane_can_represent_glob(pattern) {
        return Err(reject("UNSUPPORTED_ACTPLANE_GLOB"));
    }
    Ok(pattern)
}

// The cgroup endpoint accepts structured targets only. Preserve the native
// deletion subset without putting a PID-based DSL program on that route.
fn container_deletion_plan(
    template: &asc_policy_types::authoring::PolicyTemplate,
) -> Result<FileProtectionPolicy, TranslationRejection> {
    if template.rules.len() > 64 {
        return Err(rejection("AGENTSIGHT_FILE_TARGET_LIMIT_EXCEEDED"));
    }
    let mut targets = Vec::with_capacity(template.rules.len());
    for (index, rule) in template.rules.iter().enumerate() {
        let pattern = deletion_pattern(index, rule)?;
        let (path, kind) = match pattern.strip_suffix("/**") {
            Some(root) => (root, FileProtectionTargetKind::DirectoryTree),
            None => (pattern, FileProtectionTargetKind::ExactFile),
        };
        if path.is_empty() || path.chars().any(char::is_control) {
            return Err(rejection(&format!("RULE_{index}_UNSUPPORTED_PATH")));
        }
        targets.push(FileProtectionTarget {
            path: path.into(),
            kind,
            protections: FileProtections {
                read: false,
                ordinary_write: false,
                delete: true,
            },
            exclusions: Vec::new(),
        });
    }
    Ok(FileProtectionPolicy {
        version: FILE_PROTECTION_POLICY_VERSION,
        topology_mode: FileProtectionTopologyMode::StaticAtApply,
        targets,
    })
}

fn compile_native(
    template: &asc_policy_types::authoring::PolicyTemplate,
) -> Result<String, TranslationRejection> {
    let rules = &template.rules;
    if rules.len() > ACTPLANE_MAX_RULES {
        return Err(rejection("ACTPLANE_RULE_LIMIT_EXCEEDED"));
    }
    // Validate the whole policy before returning a plan; never apply a subset.
    for (index, rule) in rules.iter().enumerate() {
        let reject = |code| rejection(&format!("RULE_{index}_{code}"));
        let pattern = deletion_pattern(index, rule)?;
        if actplane_lowered_literal_len(pattern) > ACTPLANE_MAX_LOWERED_PATTERN_BYTES {
            return Err(reject("ACTPLANE_PATTERN_LIMIT_EXCEEDED"));
        }
        if !is_safe_dsl_pattern(pattern) {
            return Err(reject("UNSUPPORTED_ACTPLANE_PATTERN"));
        }
        if !is_safe_dsl_pattern(rule.because.as_deref().unwrap_or(DSL_REASON)) {
            // ActPlane's lexer has no quoted-string escape syntax.
            return Err(reject("UNSUPPORTED_ACTPLANE_REASON"));
        }
    }
    let mut dsl = String::from("source AGENT = exec \"**\"\n");
    for (index, rule) in rules.iter().enumerate() {
        let Resource::File { path: pattern } = &rule.target else {
            return Err(rejection(&format!("RULE_{index}_UNSUPPORTED_TARGET")));
        };
        let reason = rule.because.as_deref().unwrap_or(DSL_REASON);
        // ActPlane still maps unlink and write to OP_WRITE; translation alone
        // does not establish delete-only kernel enforcement.
        writeln!(dsl, "rule agentseccore-unlink-{index:04}:\n  block unlink file \"{pattern}\" if AGENT\n  because \"{reason}\"")
            .unwrap_or_else(|_| unreachable!("writing formatted text into String cannot fail"));
    }
    Ok(dsl)
}

fn actplane_can_represent_glob(pattern: &str) -> bool {
    if pattern.contains('?') {
        return false;
    }

    if !pattern.contains('*') {
        return true;
    }

    pattern
        .strip_suffix("/**")
        .is_some_and(|prefix| !prefix.contains('*'))
}

// Only literal paths and trailing /** reach this helper after the glob check.
fn actplane_lowered_literal_len(pattern: &str) -> usize {
    if let Some(prefix) = pattern.strip_suffix("/**") {
        return prefix.len() + 1;
    }
    pattern.len()
}

fn is_safe_dsl_pattern(pattern: &str) -> bool {
    // Paths are already nonempty and normalized; this is the DSL boundary.
    !pattern
        .chars()
        .any(|character| matches!(character, '"' | '\\') || character.is_control())
}

fn rejected(code: &str) -> TranslationOutcome {
    TranslationOutcome::Rejected(rejection(code))
}

fn rejection(code: &str) -> TranslationRejection {
    TranslationRejection {
        code: code.to_owned(),
    }
}

fn fault(code: &str) -> AdapterFault {
    AdapterFault {
        code: code.to_owned(),
    }
}
