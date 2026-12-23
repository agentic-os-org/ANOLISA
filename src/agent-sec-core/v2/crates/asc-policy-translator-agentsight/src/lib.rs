//! Pure Binding-to-AgentSight/ActPlane translation.
//!
//! This crate translates a complete immutable `PreparedBinding` into a
//! deterministic target plan. It performs no persistence, HTTP, process
//! inspection, or policy attachment.
//!
//! Native JSON uses the existing DSL subset. Cedar PST lowers to structured
//! deletion, ordinary-write and file read protection. Target filesystem
//! and live capability checks belong to the Client and deployed backend.

#![forbid(unsafe_code)]

mod plan;
pub mod selection;
mod translate;

use std::collections::{BTreeMap, BTreeSet};

use asc_policy_types::target::TranslationRejection;

pub use plan::{
    ACTPLANE_POLICY_MEDIA_TYPE, AGENTSIGHT_BINDING_PLAN_FORMAT,
    AGENTSIGHT_BINDING_PLAN_SCHEMA_VERSION, AGENTSIGHT_CGROUP_BINDING_PLAN_SCHEMA_VERSION,
    AGENTSIGHT_SESSION_BINDING_PLAN_SCHEMA_VERSION, AgentSightBindingPlan, AgentSightPolicyPlan,
    AgentSightScopePlan, AgentSightSourceBinding, FILE_PROTECTION_POLICY_MEDIA_TYPE,
};
pub use translate::AgentSightTranslator;

/// Checks a complete projected file view with the binding translator, without attaching a policy.
///
/// # Errors
/// Returns the binding translator's rejection when the view cannot be lowered to file protection.
pub fn validate_file_protection(
    files: &cedar_policy::pst::PolicySet,
) -> Result<(), TranslationRejection> {
    asc_policy_cedar::file_protection::translate_pst(files, translate::cedar_target).map(|_| ())
}

/// Returns the operations contributed by each source statement to the complete file plan.
/// Statements that yield no target have an empty set.
///
/// # Errors
/// Returns the binding translator's rejection if any target prevents admission.
pub fn file_protection_coverage(
    files: &cedar_policy::pst::PolicySet,
) -> Result<BTreeMap<String, BTreeSet<&'static str>>, TranslationRejection> {
    let mut coverage = BTreeMap::new();
    asc_policy_cedar::file_protection::translate_with_targets(
        files,
        translate::cedar_target,
        0,
        |id, _, target| {
            let ops = target.protections;
            let names: &mut BTreeSet<_> = coverage.entry(id.to_string()).or_default();
            for (name, enabled) in [
                ("read", ops.read),
                ("write", ops.ordinary_write),
                ("delete", ops.delete),
            ] {
                if enabled {
                    names.insert(name);
                }
            }
        },
    )?;
    for id in files.policies.keys() {
        coverage.entry(id.to_string()).or_default();
    }
    Ok(coverage)
}
