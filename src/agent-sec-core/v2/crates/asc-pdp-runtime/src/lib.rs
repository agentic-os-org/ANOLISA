//! Runtime authorization combines Cedar decisions with enforceable OS permissions.

#![forbid(unsafe_code)]

mod cedar;
mod decision;
mod os_permissions;
mod path_conditions;
mod request;
pub mod selection;

use asc_daemon_protocol::authorization::{Decision, OsAuthorizationRequest};
use asc_policy_cedar::selection::{Selection, ValidatedStatement};
use asc_policy_types::Validate;
use asc_policy_types::cedar::AuthorizationPolicySet;
use asc_policy_types::denial::Denial;
use cedar_policy::Schema;

use crate::cedar::CompiledPolicySet;

/// Deadline for accepting a decision; accepted approval and execution may finish later.
pub const DECISION_TTL_SECONDS: u64 = 60;

/// A version-pinned PDP.
pub struct PdpRuntime {
    version: String,
    schema: &'static Schema,
    policy: CompiledPolicySet,
}

impl PdpRuntime {
    /// Loads one PAP-derived set with global Cedar forbid precedence.
    ///
    /// # Errors
    /// Rejects invalid metadata, ineligible members, incompatible schemas or OS
    /// projections. The empty set is valid and denies every request.
    pub fn from_policy_set(snapshot: AuthorizationPolicySet) -> Result<Self, PdpError> {
        Self::load(snapshot.version, || {
            CompiledPolicySet::from_members(&snapshot.policies)
        })
    }

    /// Loads the pinned Sandbox selection. Whole statements retain their validated
    /// Cedar representation; fragments retain the ID and schema of their source.
    ///
    /// # Errors
    /// Rejects invalid version metadata, malformed fragments, and unsupported OS projections.
    pub fn from_selected<'a>(
        version: String,
        statements: impl IntoIterator<Item = (ValidatedStatement<'a>, &'a Selection)>,
    ) -> Result<Self, PdpError> {
        Self::load(version, || CompiledPolicySet::from_selected(statements))
    }

    fn load(
        version: String,
        compile: impl FnOnce() -> Result<CompiledPolicySet, PdpError>,
    ) -> Result<Self, PdpError> {
        if version.is_empty() {
            return Err(PdpError::Configuration(
                "policy set version is required".into(),
            ));
        }
        let schema = asc_policy_cedar::schema::shared_schema(
            &asc_policy_cedar::schema::embedded_reference(),
        )?;
        Ok(Self {
            version,
            schema,
            policy: compile()?,
        })
    }

    /// Evaluates one OS request without starting its target or performing approval.
    ///
    /// # Errors
    /// Rejects malformed requests. Policy
    /// denial, unsupported projections, and missing facts are returned as decisions.
    pub fn evaluate(
        &self,
        request: &OsAuthorizationRequest,
        now: u64,
    ) -> Result<Decision, PdpError> {
        self.evaluate_detailed(request, now)
            .map(|(decision, _)| decision)
    }

    /// Keeps denial provenance alongside the wire decision for the daemon's receipt.
    ///
    /// # Errors
    /// Rejects malformed requests and invalid decision deadlines.
    pub fn evaluate_detailed(
        &self,
        request: &OsAuthorizationRequest,
        now: u64,
    ) -> Result<(Decision, Option<Denial>), PdpError> {
        request.validate()?;
        self.evaluate_request(request, now)
    }

    /// Selected launch statements for offline comparison, including namespaced rule IDs.
    /// These do not represent the deployment backend or supersede request evaluation.
    pub fn selected_policies(&self) -> &cedar_policy::PolicySet {
        self.policy.selected_policies()
    }

    /// Immutable publication identity used by this runtime.
    pub fn policy_version(&self) -> &str {
        &self.version
    }
}

/// Checks launch coverage for a task draft authored against the embedded schema.
/// A runtime file operation in such a draft cannot be guaranteed at sandbox launch.
///
/// # Errors
/// Returns the same unsupported predicate or resource error as snapshot admission.
pub fn validate_os_policy_regions(policies: &cedar_policy::PolicySet) -> Result<(), PdpError> {
    let mut paths = std::collections::BTreeSet::new();
    policies
        .policies()
        .try_for_each(|policy| path_conditions::collect_boundaries(policy, false, &mut paths))
}

/// Failures admitting a snapshot or preparing an authorization result.
#[derive(Debug, thiserror::Error)]
pub enum PdpError {
    /// A caller supplied invalid typed data.
    #[error("invalid authorization input: {0}")]
    Validation(#[from] asc_policy_types::ValidationError),
    /// The shared frontend rejected the policy source.
    #[error("invalid Cedar source: {0}")]
    Cedar(#[from] asc_policy_cedar::CedarError),
    /// Publication configuration is not usable.
    #[error("invalid PDP configuration: {0}")]
    Configuration(String),
    /// A policy cannot be represented by the current OS executor.
    #[error("unsupported sandbox policy: {0}")]
    Unsupported(String),
    /// Cedar request construction or evaluation failed closed.
    #[error("Cedar evaluation failed: {0}")]
    Evaluation(String),
    /// A classified refusal and its display-safe explanation.
    #[error("authorization denied: {1}")]
    Denied(Denial, String),
}
