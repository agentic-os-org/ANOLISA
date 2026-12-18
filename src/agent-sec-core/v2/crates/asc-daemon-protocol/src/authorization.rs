//! Shared PARC request envelope and typed OS authorization contracts.

pub use asc_sandbox_types::*;
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};

/// Caller-supplied Agent classification; individual identity is not modeled yet.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct AgentPrincipal {
    /// Agent family, for example codex or qoder.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub agent_type: Option<String>,
}

/// Cedar entity reference shared by principals, actions and resources.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct EntityReference {
    /// Fully qualified Cedar entity type.
    #[serde(rename = "type")]
    pub entity_type: String,
    /// Identifier within the entity type.
    pub id: String,
}

impl EntityReference {
    /// Pairs an entity type with its identifier without interpreting application semantics.
    pub fn new(entity_type: impl Into<String>, id: impl Into<String>) -> Self {
        Self {
            entity_type: entity_type.into(),
            id: id.into(),
        }
    }
}

impl Validate for EntityReference {
    fn validate(&self) -> Result<(), ValidationError> {
        for (value, limit) in [(&self.entity_type, 256), (&self.id, 4096)] {
            if value.is_empty() || value.len() > limit || value.contains('\0') {
                return Err(ValidationError::new(
                    "entity",
                    "expected a nonempty bounded entity reference",
                ));
            }
        }
        Ok(())
    }
}

/// Command facts used by Cedar. The executor retains the environment and object identities.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct CommandRequest {
    /// Original command token.
    pub program: String,
    /// Canonical executable resolved by the caller.
    pub resolved_program: String,
    /// Ordered arguments after argv zero.
    pub args: Vec<String>,
    /// Canonical working directory.
    pub cwd: String,
}

impl From<&LaunchSpec> for CommandRequest {
    fn from(value: &LaunchSpec) -> Self {
        Self {
            program: value.program.clone(),
            resolved_program: value.resolved_program.clone(),
            args: value.args.clone(),
            cwd: value.cwd.clone(),
        }
    }
}

impl Validate for CommandRequest {
    fn validate(&self) -> Result<(), ValidationError> {
        validate_os_path(&self.resolved_program)?;
        validate_os_path(&self.cwd)?;
        if self.program.is_empty()
            || self.program.contains('\0')
            || self.args.iter().any(|a| a.contains('\0'))
        {
            return Err(ValidationError::new(
                "launch",
                "empty program or NUL in argv",
            ));
        }
        Ok(())
    }
}

/// One upper-PEP authorization request, never a policy upload.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AuthorizationRequest<C> {
    /// Identifier of this preparation attempt.
    pub request_id: String,
    /// Logical subject; attributes and their trust requirements belong to the action contract.
    pub principal: EntityReference,
    /// Action selecting a supported context and evaluator.
    pub action: EntityReference,
    /// Resource addressed by this operation.
    pub resource: EntityReference,
    /// Action-specific facts; the shared envelope has no OS dependency.
    pub context: C,
}

/// Facts required by the OS process authorization adapter.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct OsAuthorizationContext {
    /// Identifier of the invocation across authorization and execution.
    pub execution_id: String,
    /// Require the shell launcher to claim this invocation before the decision expires.
    #[serde(default, skip_serializing_if = "std::ops::Not::not")]
    pub shell_handoff: bool,
    /// Extra resources requested for this invocation. Each requires confirmation
    /// and must survive the normal PAP projection in full.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub additional_permissions: Vec<ApprovalTarget>,
    /// Caller-declared classification, never an authenticated identity.
    pub agent: AgentPrincipal,
    /// Fully prepared launch.
    pub launch: CommandRequest,
    /// Command proposal including launch dependencies, before explicit additions.
    pub requested_permissions: OsPermissionSet,
}

impl OsAuthorizationContext {
    /// Combine explicit additions with the proposal for both PDP projection and PEP enforcement.
    /// The request digest and review evidence retain the two inputs separately.
    ///
    /// # Errors
    /// Rejects unsupported targets and invalid or oversized combined permissions.
    pub fn combined_permissions(&self) -> Result<OsPermissionSet, ValidationError> {
        let mut permissions = self.requested_permissions.clone();
        for target in &self.additional_permissions {
            match target {
                ApprovalTarget::Network => permissions.network.mode = NetworkMode::Full,
                ApprovalTarget::Filesystem {
                    path,
                    right,
                    excluded_paths,
                    scope: Some(_),
                } if path != "/" && excluded_paths.is_empty() => {
                    // A subtree grant replaces the isolated cwd with the requested host directory.
                    if permissions
                        .execution
                        .cwd_entry
                        .as_ref()
                        .is_some_and(|cwd| path_contains(path, cwd))
                    {
                        permissions.execution.cwd_entry = None;
                    }
                    permissions.filesystem.rules.push(FilesystemRule {
                        effect: RuleEffect::Allow,
                        path: path.clone(),
                        rights: vec![*right],
                        excluded_paths: Vec::new(),
                    });
                }
                _ => {
                    return Err(ValidationError::new(
                        "additional_permissions",
                        "unsupported additional permission",
                    ));
                }
            }
        }
        permissions.validate()?;
        Ok(permissions)
    }
}

/// OS adapter specialization of the public PARC request envelope.
pub type OsAuthorizationRequest = AuthorizationRequest<OsAuthorizationContext>;

impl OsAuthorizationRequest {
    /// Binds one OS invocation to the supported action and synthetic subject.
    pub fn new(request_id: String, context: OsAuthorizationContext) -> Self {
        Self {
            request_id,
            principal: EntityReference::new("SecCore::Subject", "request"),
            action: EntityReference::new("SecCore::Action", "process.spawn"),
            resource: EntityReference::new("SecCore::Process", context.launch.program.clone()),
            context,
        }
    }
}

/// AARM decision states.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "SCREAMING_SNAKE_CASE")]
pub enum DecisionVerdict {
    /// The supplied action is authorized.
    Allow,
    /// No execution is authorized.
    Deny,
    /// A fully rechecked candidate is authorized.
    Modify,
    /// The bound action awaits local approval.
    StepUp,
    /// More preparation is required, with no execution right.
    Defer,
}

/// Object scope pinned by the PEP for an explicit filesystem request.
#[derive(Debug, Clone, Copy, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FileScope {
    /// One non-directory object.
    Point,
    /// A directory and all its descendants.
    Subtree,
}

/// The part of a fixed invocation that triggered confirmation, not a separate grant.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case", deny_unknown_fields)]
pub enum ApprovalTarget {
    /// Command-level confirmation, including requirements retained after a transform.
    Execution {
        /// The requirement came from the original command before policy transformation.
        original_request: bool,
    },
    /// A final, enforceable filesystem region requiring confirmation.
    Filesystem {
        /// Canonical region root; a real directory includes its descendants.
        path: String,
        /// Write retains the OS permission contract, including read access.
        right: FileRight,
        /// Explicit additions carry the bound scope. Policy advice may lack path facts.
        #[serde(default, skip_serializing_if = "Option::is_none")]
        scope: Option<FileScope>,
        /// More-specific regions are evaluated independently and excluded from this item.
        #[serde(default, skip_serializing_if = "Vec::is_empty")]
        excluded_paths: Vec<String>,
    },
    /// Host networking without target or port filtering.
    Network,
}

/// Display provenance bound to the same immutable decision as the final launch and permissions.
#[derive(Debug, Clone, PartialEq, Eq, PartialOrd, Ord, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ApprovalRequirement {
    /// The execution or resource access that requires confirmation.
    pub target: ApprovalTarget,
    /// Human-facing policy message; a reason code is not treated as explanatory prose.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
}

/// Why a requested filesystem right was removed from a policy region.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RemovalReason {
    /// No PAP permit grants this access.
    NoMatchingPermit,
    /// A PAP forbid takes precedence over any permit.
    ExplicitForbid,
    /// The backend cannot grant write without read.
    ReadRequired,
}

/// Diagnostic evidence only. A removed right is never an approval target.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct PermissionRemoval {
    /// Root of a region. More specific boundaries take precedence.
    pub path: String,
    /// Removed operation.
    pub right: FileRight,
    /// Reason for the restriction.
    pub reason: RemovalReason,
}

/// Version- and request-bound result from the PDP.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct Decision {
    /// Unique decision identifier used for receipts and replay rejection.
    pub decision_id: String,
    /// Preparation attempt that produced this result.
    pub request_id: String,
    /// Invocation to which this result belongs.
    pub execution_id: String,
    /// SHA-256 of the complete canonical request representation.
    pub request_digest: String,
    /// Published policy snapshot identifier.
    pub policy_version: String,
    /// Unix-second deadline for the PEP to accept this decision for one invocation.
    /// Once accepted, approval and execution may finish after this deadline.
    pub expires_at: u64,
    /// Bound logical Agent.
    pub principal: AgentPrincipal,
    /// Bound final launch.
    pub launch: CommandRequest,
    /// Decision state.
    pub verdict: DecisionVerdict,
    /// Present only for executable or approval-pending decisions.
    #[serde(default)]
    pub effective_permissions: Option<OsPermissionSet>,
    /// Human-readable explanation.
    pub reason: String,
    /// Only requirements that triggered approval; never the complete permission set.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub approval_requirements: Vec<ApprovalRequirement>,
    /// Filesystem restrictions remain visible even when the verdict is `STEP_UP`.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub permission_removals: Vec<PermissionRemoval>,
    /// All applicable warning advice.
    pub warnings: Vec<String>,
    /// Point-only rights are enforceable only when these paths are files.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub require_files: Vec<String>,
}

impl Decision {
    /// Checks the contract a PEP must bind before approval or handoff.
    /// The local backend separately verifies every supplied identity against the actual object.
    ///
    /// # Errors
    /// Rejects command substitution, different permissions, aliases, and mismatched object scopes.
    pub fn validate_execution(&self, spec: &ExecutionSpec) -> Result<(), ValidationError> {
        spec.validate()?;
        if CommandRequest::from(&spec.launch) != self.launch
            || self.effective_permissions.as_ref() != Some(&spec.permissions)
        {
            return Err(ValidationError::new(
                "execution",
                "execution handoff does not match decision",
            ));
        }
        let bound_scope = |path: &str| {
            spec.path_facts
                .iter()
                .find(|f| f.path == path && f.canonical_path == path)
                .map(|f| {
                    if f.is_directory {
                        FileScope::Subtree
                    } else {
                        FileScope::Point
                    }
                })
        };
        for path in spec
            .permissions
            .filesystem
            .rules
            .iter()
            .map(|r| &r.path)
            .chain(&spec.permissions.execution.deny_paths)
        {
            if bound_scope(path).is_none() {
                return Err(ValidationError::new(
                    "execution",
                    format!("policy path has a different canonical target: {path}"),
                ));
            }
        }
        // A broad policy can permit either kind of object, but approval binds only one.
        for requirement in &self.approval_requirements {
            if let ApprovalTarget::Filesystem {
                path,
                scope: Some(scope),
                ..
            } = &requirement.target
                && bound_scope(path) != Some(*scope)
            {
                return Err(ValidationError::new(
                    "execution",
                    format!("approved scope does not match bound object: {path}"),
                ));
            }
        }
        if self
            .require_files
            .iter()
            .any(|path| bound_scope(path) != Some(FileScope::Point))
        {
            return Err(ValidationError::new(
                "execution",
                "point-only policy cannot authorize directory descendants",
            ));
        }
        Ok(())
    }
}

/// Upper PEP receipt; direct CLI execution does not send one.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ExecutionReceipt {
    /// PDP decision being implemented.
    pub decision_id: String,
    /// Bound preparation attempt.
    pub request_id: String,
    /// Bound invocation.
    pub execution_id: String,
    /// Result of the explicit approval callback, if requested.
    pub approval: Option<bool>,
    /// Actual outcome, including failures before target exec.
    pub result: ExecutionResult,
    /// Unix time at result collection.
    pub recorded_at: u64,
}

/// Confirms durable recording, not successful target execution.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ReceiptAck {
    /// Recorded decision identifier.
    pub decision_id: String,
    /// True only after checked storage writes complete.
    pub recorded: bool,
}

/// A host handoff never changes or reevaluates the authorized invocation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ClaimPhase {
    /// Accept before expiry, then wait for host approval without consuming the deadline.
    Accept,
    /// Reserve an automatic review before exposing the execution handoff.
    AcceptAuto,
    /// Cancel a lost auto-review RPC and confirm that native approval is required.
    ManualFallback,
    /// Accept one shell decision and pin its execution plan before presenting approval.
    PrepareShell,
    /// Bind the shell approval or handoff outcome to the original prepared decision.
    ResumeShell,
    /// Transfer a host-approved invocation with its pinned environment exactly once.
    Execute,
    /// Transfer a shell invocation once, exclusively to its native-environment execution path.
    ExecuteShell,
    /// The foreground host has finished with this invocation.
    Abandon,
    /// The serial host has advanced beyond the previous tool in this run.
    FinishRun,
}

/// Owner-bound handoff of an existing decision, not a new authorization request.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct DecisionClaim {
    /// Decision previously returned to this Unix peer; omitted for run cleanup and shell resumption.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub decision_id: String,
    /// Original shell execution identifier used to resume a prepared decision.
    #[serde(default, skip_serializing_if = "String::is_empty")]
    pub execution_id: String,
    /// SHA-256 of the original shell input, required only for preparation and resumption.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub shell_input_digest: Option<String>,
    /// Requested handoff transition.
    pub phase: ClaimPhase,
    /// Cosh run owning this handoff, present on accept or run cleanup.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub run_id: Option<String>,
    /// Pinned local state transferred only when accepting a decision.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub execution: Option<ExecutionPlan>,
}

/// Immutable invocation retained by the daemon while the host asks the user.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct AcceptedAuthorization {
    /// Pinned by the PEP before presenting any approval.
    pub execution: ExecutionPlan,
    /// Original request bound to the decision.
    pub request: OsAuthorizationRequest,
    /// Final decision; callers cannot replace it during handoff.
    pub decision: Decision,
    /// Time at which the PEP accepted the decision before asking the user.
    pub accepted_at: u64,
}

/// A consumed or already completed handoff has no invocation to execute again.
#[derive(Debug, Serialize, Deserialize)]
#[serde(deny_unknown_fields)]
pub struct ClaimResponse {
    /// Correlates this response with the requested decision.
    pub decision_id: String,
    /// Original verdict for a resumed shell handoff.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub verdict: Option<DecisionVerdict>,
    /// Returned only to the first executor.
    pub authorization: Option<AcceptedAuthorization>,
}

impl Validate for OsAuthorizationRequest {
    fn validate(&self) -> Result<(), ValidationError> {
        self.validate_envelope()?;
        if self.principal != EntityReference::new("SecCore::Subject", "request")
            || self.action != EntityReference::new("SecCore::Action", "process.spawn")
            || self.resource
                != EntityReference::new("SecCore::Process", &self.context.launch.program)
        {
            return Err(ValidationError::new(
                "request",
                "unsupported OS subject/action or mismatched resource",
            ));
        }
        let id = &self.context.execution_id;
        if id.is_empty() || id.len() > 256 || id.contains('\0') {
            return Err(ValidationError::new(
                "context.execution_id",
                "expected a nonempty bounded identifier",
            ));
        }
        self.context.agent.validate()?;
        self.context.launch.validate()?;
        if let Some(path) = &self.context.requested_permissions.execution.cwd_entry
            && path != &self.context.launch.cwd
        {
            return Err(ValidationError::new(
                "cwd_entry",
                format!("not the launch cwd: {path}"),
            ));
        }
        if self.context.additional_permissions.len() > 32 {
            return Err(ValidationError::new(
                "additional_permissions",
                "too many additional permissions",
            ));
        }
        self.context.requested_permissions.validate()
    }
}

impl Validate for AgentPrincipal {
    fn validate(&self) -> Result<(), ValidationError> {
        if let Some(agent_type) = &self.agent_type
            && (agent_type.is_empty() || agent_type.len() > 256 || agent_type.contains('\0'))
        {
            return Err(ValidationError::new(
                "principal.agentType",
                "expected a nonempty bounded type name",
            ));
        }
        Ok(())
    }
}

impl<C> AuthorizationRequest<C> {
    /// Validates shared metadata; consumers must also validate their action and context.
    ///
    /// # Errors
    /// Rejects malformed identifiers and invalid entity references.
    pub fn validate_envelope(&self) -> Result<(), ValidationError> {
        if self.request_id.is_empty()
            || self.request_id.len() > 256
            || self.request_id.contains('\0')
        {
            return Err(ValidationError::new(
                "request",
                "invalid request identifier",
            ));
        }
        self.principal.validate()?;
        self.action.validate()?;
        self.resource.validate()
    }
}

impl<C: Serialize> AuthorizationRequest<C> {
    /// Hashes the complete request envelope, including the consumer-specific context.
    ///
    /// # Errors
    /// Returns a serialization error rather than producing a partial binding.
    pub fn digest(&self) -> Result<String, ValidationError> {
        let bytes =
            serde_json::to_vec(self).map_err(|e| ValidationError::new("request", e.to_string()))?;
        Ok(format!("{:x}", Sha256::digest(bytes)))
    }
}
