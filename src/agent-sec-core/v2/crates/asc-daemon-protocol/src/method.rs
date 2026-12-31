//! Closed daemon method inventory and access metadata.
//!
//! PAP administration requires a Policy administrator. Action capabilities,
//! observability ingestion, and owner-scoped queries accept any authenticated
//! local peer; the query family is additionally row-scoped to the caller's
//! owner by the handler. Process diagnostics require a separate grant.
//! Secret-gateway administration retains Policy
//! administrator metadata and additionally requires authenticated UID 0 in the
//! gateway handler. Status and CA queries accept local peers; the runtime
//! scopes non-root status to domains owned by the peer's UID. The closed
//! inventory rejects unregistered methods before authorization rather than
//! defaulting into a family.

/// Read the complete request-eligible PAP set for offline analysis.
pub const INTENT_SNAPSHOT: &str = "intent.authorization_snapshot";
/// Create one Policy identity from an authored template.
pub const POLICY_TEMPLATES_CREATE: &str = "policy.templates.create";
/// Update one existing Policy identity.
pub const POLICY_TEMPLATES_UPDATE: &str = "policy.templates.update";
/// Read one exact current Policy revision.
pub const POLICY_TEMPLATES_GET: &str = "policy.templates.get";
/// List current Policies.
pub const POLICY_TEMPLATES_LIST: &str = "policy.templates.list";
/// Delete one exact current Policy revision.
pub const POLICY_TEMPLATES_DELETE: &str = "policy.templates.delete";
/// Read an assignment and its lifecycle status.
pub const POLICY_SCOPES_GET: &str = "policy.scopes.get";
/// List current Scopes.
pub const POLICY_SCOPES_LIST: &str = "policy.scopes.list";
/// Read one current Binding spec and lifecycle status.
pub const POLICY_BINDINGS_GET: &str = "policy.bindings.get";
/// List current Bindings and lifecycle statuses.
pub const POLICY_BINDINGS_LIST: &str = "policy.bindings.list";

/// Authorize an OS execution request without launching the target.
pub const AUTHORIZATION_EVALUATE: &str = "authorization.evaluate";
/// Record the result of applying a previously issued decision.
pub const AUTHORIZATION_REPORT: &str = "authorization.report";
/// Accept or consume a host handoff without reevaluating its policy.
pub const AUTHORIZATION_CLAIM: &str = "authorization.claim";
/// Bind a user prompt to one Cosh run, without granting permissions.
pub const GUARDIAN_BIND: &str = "guardian.bind";
/// Release a finished Cosh turn without affecting the next one.
pub const GUARDIAN_END: &str = "guardian.end";
/// Review one pending, accepted Cosh invocation.
pub const GUARDIAN_REVIEW: &str = "guardian.review";
/// Complete runtime authorization inventory.
pub const AUTHORIZATION_METHODS: [&str; 3] = [
    AUTHORIZATION_EVALUATE,
    AUTHORIZATION_REPORT,
    AUTHORIZATION_CLAIM,
];

/// One authorization operation resolved before parameter decoding.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AuthorizationMethod {
    /// Evaluate one execution request.
    Evaluate,
    /// Persist an execution receipt.
    Report,
    /// Transfer an accepted invocation between host processes.
    Claim,
}

/// Append one observability record using `OTel` attribution.
pub const OBS_RECORD: &str = "obs.record";

/// Query recent file denials for a live process tree.
pub const VIOLATIONS_QUERY: &str = "violations.query";

/// Check daemon responsiveness and process uptime.
pub const DAEMON_HEALTH: &str = "daemon.health";

/// Extract unconfirmed fields for local interactive review.
pub const INTENT_EXTRACT: &str = "intent.extract";
/// Propose an initial task candidate without granting approval.
pub const INTENT_PROPOSE: &str = "intent.propose";

/// Generates unapproved Cedar from command/cwd without modifying existing policies.
pub const INTENT_PROPOSE_COMMAND: &str = "intent.propose_command";

/// Checks a proposed tool action against a caller-supplied task.
pub const INTENT_DRIFT: &str = "intent.drift";
/// Enqueues a background check of a proposed tool action.
pub const INTENT_DRIFT_OBSERVE: &str = "intent.drift.observe";
/// Records a Cosh trajectory event or returns its advisory shadow result.
pub const INTENT_TRAJECTORY: &str = "intent.trajectory";
/// Reads the authenticated local peer's recent drift observations.
pub const INTENT_DRIFT_OBSERVATIONS: &str = "intent.drift.observations";

/// Whether a method uses the shared intent request budget.
pub fn is_intent_method(name: &str) -> bool {
    matches!(
        name,
        INTENT_EXTRACT
            | INTENT_SNAPSHOT
            | INTENT_PROPOSE
            | INTENT_PROPOSE_COMMAND
            | INTENT_DRIFT
            | INTENT_DRIFT_OBSERVE
            | INTENT_DRIFT_OBSERVATIONS
            | INTENT_TRAJECTORY
    )
}

/// Scan one Bash or Python snippet for pre-execution security issues.
pub const ACTION_CODE_SCAN: &str = "action.code_scan";
/// Detect personal information and credentials without authorizing an operation.
pub const ACTION_PII_SCAN: &str = "action.pii_scan";
/// Scan one prompt for injection or jailbreak attempts before it reaches a model.
pub const ACTION_PROMPT_SCAN: &str = "action.prompt_scan";
/// Probe that the models a prompt-scan mode requires are ready to serve.
pub const ACTION_PROMPT_SCAN_WARMUP: &str = "action.prompt_scan.warmup";
/// Manage Skill scanning, integrity, history and activation.
pub const ACTION_SKILL_SEC: &str = "action.skill_sec";

/// Start the credential gateway for prepared Scopes.
pub const GATEWAY_ENABLE: &str = "gateway.enable";
/// Withdraw routing and stop the credential gateway.
pub const GATEWAY_DISABLE: &str = "gateway.disable";
/// Report gateway execution state without credential values.
pub const GATEWAY_STATUS: &str = "gateway.status";
/// Globally retire a credential pair and revoke its grants.
pub const GATEWAY_KEY_REMOVE: &str = "gateway.key.remove";
/// List protected pair identifiers without values.
pub const GATEWAY_KEY_LIST: &str = "gateway.key.list";
/// Return the shared public CA bundle path while the gateway is ready.
pub const GATEWAY_CA: &str = "gateway.ca";

/// Complete secret-gateway method inventory for this protocol version.
pub const GATEWAY_METHODS: [&str; 6] = [
    GATEWAY_ENABLE,
    GATEWAY_DISABLE,
    GATEWAY_STATUS,
    GATEWAY_KEY_REMOVE,
    GATEWAY_KEY_LIST,
    GATEWAY_CA,
];

/// Return the dashboard summary of the caller's own security events.
pub const SEC_SUMMARY: &str = "sec.summary";
/// List the caller's own security events, newest first.
pub const SEC_EVENTS_LIST: &str = "sec.events.list";
/// Return one of the caller's own security events by id.
pub const SEC_EVENTS_GET: &str = "sec.events.get";
/// Count the caller's own security events grouped by one field.
pub const SEC_EVENTS_COUNT_BY: &str = "sec.events.count_by";

/// Lists owner-qualified observability sessions.
pub const OBS_SESSIONS_LIST: &str = "obs.sessions.list";
/// Lists runs within one owner-qualified session.
pub const OBS_RUNS_LIST: &str = "obs.runs.list";
/// Lists observations and their same-owner security correlations.
pub const OBS_TIMELINE_GET: &str = "obs.timeline.get";
/// Read-only observability query inventory.
pub const OBS_QUERY_METHODS: [&str; 3] = [OBS_SESSIONS_LIST, OBS_RUNS_LIST, OBS_TIMELINE_GET];

/// Bounded read-only observability operations.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ObservabilityQueryMethod {
    /// Owner-qualified session summaries.
    Sessions,
    /// Runs within a session.
    Runs,
    /// Observations and optional security correlations.
    Timeline,
}

/// Complete PAP method inventory for this protocol version.
pub const PAP_METHODS: [&str; 9] = [
    POLICY_TEMPLATES_CREATE,
    POLICY_TEMPLATES_UPDATE,
    POLICY_TEMPLATES_GET,
    POLICY_TEMPLATES_LIST,
    POLICY_TEMPLATES_DELETE,
    POLICY_SCOPES_GET,
    POLICY_SCOPES_LIST,
    POLICY_BINDINGS_GET,
    POLICY_BINDINGS_LIST,
];

/// Complete Action-capability method inventory for this protocol version.
pub const ACTION_METHODS: [&str; 5] = [
    ACTION_CODE_SCAN,
    ACTION_PII_SCAN,
    ACTION_PROMPT_SCAN,
    ACTION_PROMPT_SCAN_WARMUP,
    ACTION_SKILL_SEC,
];

/// Complete read-only query method inventory for this protocol version.
///
/// The v1 observability query methods (`obs.sessions.list`, `obs.runs.list`,
/// `obs.timeline.get`) stay outside this inventory until the observability
/// stream carries an owner column, because exposing them without one would
/// turn the system daemon into a cross-UID reader (issue #6608).
pub const QUERY_METHODS: [&str; 4] = [
    SEC_SUMMARY,
    SEC_EVENTS_LIST,
    SEC_EVENTS_GET,
    SEC_EVENTS_COUNT_BY,
];

/// One Policy operation resolved from its exact wire method.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PolicyMethod {
    /// Create.
    Create,
    /// Update.
    Update,
    /// Get.
    Get,
    /// List.
    List,
    /// Delete.
    Delete,
}

/// One Scope operation resolved from its exact wire method.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ScopeMethod {
    /// Get.
    Get,
    /// List.
    List,
}

/// One Binding operation resolved from its exact wire method.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum BindingMethod {
    /// Get current state.
    Get,
    /// List current state.
    List,
}

/// One PAP operation resolved before parameter decoding.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum PapMethod {
    /// Policy operation.
    Policy(PolicyMethod),
    /// Scope operation.
    Scope(ScopeMethod),
    /// Binding operation.
    Binding(BindingMethod),
}

/// One Action-capability operation resolved from its exact wire method.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum ActionMethod {
    /// Pre-execution code scan.
    CodeScan,
    /// PII and credential scan.
    PiiScan,
    /// Pre-execution prompt scan.
    PromptScan,
    /// Readiness probe for the models a prompt-scan mode requires.
    PromptScanWarmup,
    /// `SkillSec` core operations.
    SkillSec,
}

/// One read-only security-event query resolved from its exact wire method.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum QueryMethod {
    /// Dashboard aggregates plus the newest rows.
    Summary,
    /// Paginated rows, newest first.
    EventsList,
    /// One row by id, scoped to the caller.
    EventsGet,
    /// Grouped counts over the caller's rows.
    EventsCountBy,
}

/// One secret-gateway operation resolved from its exact wire method.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum GatewayMethod {
    /// Start serving.
    Enable,
    /// Stop serving.
    Disable,
    /// Value-free report.
    Status,
    /// Withdraw a credential pair.
    KeyRemove,
    /// List pair identifiers.
    KeyList,
    /// Query the shared public CA bundle path.
    Ca,
}

/// Closed daemon method identity.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MethodId {
    /// Local-peer proposals over submitted materials, without authorization or publication.
    IntentPropose,
    /// Extract untrusted suggestions from task text.
    IntentExtract,
    /// Read request policies for local intent verification as an administrator.
    IntentSnapshot,
    /// Derives Cedar requirements for one command; no authorization or publication side effects.
    IntentProposeCommand,
    /// Advisory intent drift check of a proposed tool action.
    IntentDrift,
    /// Background intent drift admission.
    IntentDriftObserve,
    /// Reads owner-scoped intent drift history.
    IntentDriftObservations,
    /// Native trajectory ingestion and shadow review.
    IntentTrajectory,
    /// Record the task for automatic review.
    GuardianBind,
    /// Release the matching task at turn end.
    GuardianEnd,
    /// Review an immutable sandbox handoff.
    GuardianReview,
    /// Runtime authorization and owner-bound execution reporting.
    Authorization(AuthorizationMethod),
    /// Cross-UID file denial diagnostics.
    ViolationsQuery,
    /// Process health for any authenticated local peer.
    Health,
    /// Read-only owner-authorized observability query.
    ObservabilityQuery(ObservabilityQueryMethod),
    /// PAP administration method.
    Pap(PapMethod),
    /// Action capability method.
    Action(ActionMethod),
    /// Single-record observability ingestion.
    ObservabilityRecord,
    /// Read-only owner-scoped query method.
    Query(QueryMethod),
    /// Secret-gateway method.
    Gateway(GatewayMethod),
}

/// Server-owned access policy for a method.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AccessPolicy {
    /// Requires an explicit diagnostic grant for the authenticated peer UID.
    ProcessDiagnostics,
    /// Requires a server-assigned Policy administrator principal.
    PolicyAdministrator,
    /// Requires only a kernel-authenticated local peer, of any role.
    ///
    /// The code scanner is an advisory pre-execution gate an agent consults for
    /// itself; gating it behind Policy administration would put it out of reach
    /// of the very callers it exists to serve. Peer authentication by the
    /// transport is still required — this is not an anonymous method.
    LocalUser,
}

/// Static method metadata used by authorization before application dispatch.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub struct Metadata {
    /// Required server-owned access policy.
    pub access: AccessPolicy,
}

impl MethodId {
    /// Returns authorization metadata for this exact method.
    pub const fn metadata(self) -> Metadata {
        match self {
            Self::ViolationsQuery => Metadata {
                access: AccessPolicy::ProcessDiagnostics,
            },
            Self::Pap(_)
            | Self::IntentSnapshot
            | Self::Gateway(
                GatewayMethod::Enable
                | GatewayMethod::Disable
                | GatewayMethod::KeyRemove
                | GatewayMethod::KeyList,
            ) => Metadata {
                access: AccessPolicy::PolicyAdministrator,
            },
            // Action capabilities, observability ingestion, and read-only
            // queries share one access policy: any kernel-authenticated local
            // peer. The query family adds row-level owner scoping inside its
            // handler, derived from the transport-authenticated principal
            // rather than from the request. Gateway status uses the authenticated
            // peer UID; the shared public CA query carries no Scope authority.
            Self::Health
            | Self::IntentExtract
            | Self::IntentPropose
            | Self::IntentProposeCommand
            | Self::IntentDrift
            | Self::IntentDriftObserve
            | Self::IntentDriftObservations
            | Self::IntentTrajectory
            | Self::GuardianBind
            | Self::GuardianEnd
            | Self::GuardianReview
            | Self::Gateway(GatewayMethod::Status | GatewayMethod::Ca)
            | Self::Authorization(_)
            | Self::Action(_)
            | Self::ObservabilityRecord
            | Self::Query(_)
            | Self::ObservabilityQuery(_) => Metadata {
                access: AccessPolicy::LocalUser,
            },
        }
    }
}

/// Resolves an exact wire method without inspecting its parameters.
pub fn resolve(method: &str) -> Option<MethodId> {
    match method {
        VIOLATIONS_QUERY => Some(MethodId::ViolationsQuery),
        DAEMON_HEALTH => Some(MethodId::Health),
        INTENT_EXTRACT => Some(MethodId::IntentExtract),
        INTENT_SNAPSHOT => Some(MethodId::IntentSnapshot),
        INTENT_PROPOSE => Some(MethodId::IntentPropose),
        INTENT_PROPOSE_COMMAND => Some(MethodId::IntentProposeCommand),
        INTENT_DRIFT => Some(MethodId::IntentDrift),
        INTENT_DRIFT_OBSERVE => Some(MethodId::IntentDriftObserve),
        INTENT_TRAJECTORY => Some(MethodId::IntentTrajectory),
        INTENT_DRIFT_OBSERVATIONS => Some(MethodId::IntentDriftObservations),
        GUARDIAN_BIND => Some(MethodId::GuardianBind),
        GUARDIAN_END => Some(MethodId::GuardianEnd),
        GUARDIAN_REVIEW => Some(MethodId::GuardianReview),
        AUTHORIZATION_EVALUATE => Some(MethodId::Authorization(AuthorizationMethod::Evaluate)),
        AUTHORIZATION_REPORT => Some(MethodId::Authorization(AuthorizationMethod::Report)),
        AUTHORIZATION_CLAIM => Some(MethodId::Authorization(AuthorizationMethod::Claim)),
        POLICY_TEMPLATES_CREATE => Some(MethodId::Pap(PapMethod::Policy(PolicyMethod::Create))),
        POLICY_TEMPLATES_UPDATE => Some(MethodId::Pap(PapMethod::Policy(PolicyMethod::Update))),
        POLICY_TEMPLATES_GET => Some(MethodId::Pap(PapMethod::Policy(PolicyMethod::Get))),
        POLICY_TEMPLATES_LIST => Some(MethodId::Pap(PapMethod::Policy(PolicyMethod::List))),
        POLICY_TEMPLATES_DELETE => Some(MethodId::Pap(PapMethod::Policy(PolicyMethod::Delete))),
        POLICY_SCOPES_GET => Some(MethodId::Pap(PapMethod::Scope(ScopeMethod::Get))),
        POLICY_SCOPES_LIST => Some(MethodId::Pap(PapMethod::Scope(ScopeMethod::List))),
        POLICY_BINDINGS_GET => Some(MethodId::Pap(PapMethod::Binding(BindingMethod::Get))),
        POLICY_BINDINGS_LIST => Some(MethodId::Pap(PapMethod::Binding(BindingMethod::List))),
        OBS_SESSIONS_LIST => Some(MethodId::ObservabilityQuery(
            ObservabilityQueryMethod::Sessions,
        )),
        OBS_RUNS_LIST => Some(MethodId::ObservabilityQuery(ObservabilityQueryMethod::Runs)),
        OBS_TIMELINE_GET => Some(MethodId::ObservabilityQuery(
            ObservabilityQueryMethod::Timeline,
        )),
        OBS_RECORD => Some(MethodId::ObservabilityRecord),
        ACTION_CODE_SCAN => Some(MethodId::Action(ActionMethod::CodeScan)),
        ACTION_PII_SCAN => Some(MethodId::Action(ActionMethod::PiiScan)),
        ACTION_PROMPT_SCAN => Some(MethodId::Action(ActionMethod::PromptScan)),
        ACTION_PROMPT_SCAN_WARMUP => Some(MethodId::Action(ActionMethod::PromptScanWarmup)),
        ACTION_SKILL_SEC => Some(MethodId::Action(ActionMethod::SkillSec)),
        GATEWAY_ENABLE => Some(MethodId::Gateway(GatewayMethod::Enable)),
        GATEWAY_DISABLE => Some(MethodId::Gateway(GatewayMethod::Disable)),
        GATEWAY_STATUS => Some(MethodId::Gateway(GatewayMethod::Status)),
        GATEWAY_KEY_REMOVE => Some(MethodId::Gateway(GatewayMethod::KeyRemove)),
        GATEWAY_KEY_LIST => Some(MethodId::Gateway(GatewayMethod::KeyList)),
        GATEWAY_CA => Some(MethodId::Gateway(GatewayMethod::Ca)),
        SEC_SUMMARY => Some(MethodId::Query(QueryMethod::Summary)),
        SEC_EVENTS_LIST => Some(MethodId::Query(QueryMethod::EventsList)),
        SEC_EVENTS_GET => Some(MethodId::Query(QueryMethod::EventsGet)),
        SEC_EVENTS_COUNT_BY => Some(MethodId::Query(QueryMethod::EventsCountBy)),
        _ => None,
    }
}

/// Returns metadata for an exact registered method.
pub fn metadata(method: &str) -> Option<Metadata> {
    resolve(method).map(MethodId::metadata)
}

#[cfg(test)]
mod authorization_tests {
    use super::*;

    #[test]
    fn runtime_authorization_is_an_explicit_local_peer_inventory() {
        for method in AUTHORIZATION_METHODS {
            let resolved = resolve(method).expect("registered");
            assert!(matches!(resolved, MethodId::Authorization(_)));
            assert_eq!(resolved.metadata().access, AccessPolicy::LocalUser);
        }
        assert!(resolve("authorization.execute").is_none());
    }
}
