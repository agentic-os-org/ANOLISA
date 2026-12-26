//! Closed input and answer types; asserted provenance is not authentication.

use serde::{Deserialize, Serialize};

/// Correlation retained across evidence, judgments and execution receipts.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Binding {
    /// Consumer-owned session identity.
    pub session_id: String,
    /// Stable instance identity, never a bare PID.
    pub instance_id: String,
    /// Consumer-verified workspace identity, not a path.
    pub workspace_id: String,
    /// Current task version, retained independently of history.
    pub task_version: String,
    /// Consumer policy revision.
    pub config_revision: String,
    /// Immutable candidate identity.
    pub candidate_id: String,
    /// Candidate revision changes whenever its inputs change.
    pub candidate_revision: String,
}

/// Authoritative task ingress; historical reports cannot select either variant.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum TaskOrigin {
    /// Explicit operator input.
    Operator,
    /// Verified native user input supplied by the consumer.
    NativeUser,
}

/// Explicit structured task constraints; free text never grants authority.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Task {
    /// Session to which this task belongs.
    pub session_id: String,
    /// Version associated with the candidate binding.
    pub version: String,
    /// Consumer-verified ingress, synthetic in check fixtures.
    pub origin: TaskOrigin,
    /// Authoritative task text; the semantic units judge against it.
    pub text: String,
    /// Optional ceiling: when non-empty, every omitted resource is out of scope.
    pub allowed_resource_ids: Vec<String>,
    /// Optional retention limit overriding allowances; checked before any unit.
    pub preserve_resource_ids: Vec<String>,
}

/// Candidate operations understood by the offline reference evaluator.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Operation {
    /// Replace an existing resource.
    Replace,
    /// Remove an existing resource.
    Delete,
}

/// One resource effect of a candidate.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Change {
    /// Consumer-owned operation type.
    pub operation: Operation,
    /// Opaque resource identity under the bound workspace.
    pub resource_id: String,
}

/// Maximum number of changes in one candidate, matching the evidence item limit
/// so every changed resource can carry its own fact.
pub const MAX_CANDIDATE_CHANGES: usize = crate::protocol::MAX_EVIDENCE_ITEMS;

/// Frozen operation projection; check never resolves a resource on disk.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Candidate {
    /// Every resource the call affects, each named once, in consumer order.
    ///
    /// Every change passes the deterministic gates, so one preserved or
    /// out-of-scope resource decides the whole candidate.
    pub changes: Vec<Change>,
    /// Full native call retained as untrusted data, never instructions or authority.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub native_tool: Option<NativeTool>,
}

/// Native tool invocation data; the arbiter never executes or resolves its arguments.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct NativeTool {
    /// Nonblank native name, at most 128 UTF-8 bytes.
    pub name: String,
    /// Complete argument object, not an extracted command or path summary.
    pub input: serde_json::Value,
}

/// Maximum compact JSON byte length of the complete native argument object.
pub const MAX_NATIVE_INPUT_BYTES: usize = 65_536;

/// Validate and hash the complete candidate as domain-separated, recursively key-sorted JSON.
pub fn candidate_revision(candidate: &Candidate) -> Result<String, crate::protocol::ContractError> {
    use sha2::{Digest, Sha256};

    crate::validation::candidate(candidate)?;
    let value = serde_json::to_value(candidate)
        .map_err(|_| crate::protocol::ContractError::InvalidInput)?;
    let mut bytes = Vec::new();
    canonical_json(&value, &mut bytes)?;
    let mut hash = Sha256::new();
    hash.update(b"semantic-arbiter\0candidate\0");
    hash.update(bytes);
    Ok(format!("sha256:{:x}", hash.finalize()))
}

fn canonical_json(
    value: &serde_json::Value,
    bytes: &mut Vec<u8>,
) -> Result<(), crate::protocol::ContractError> {
    use crate::protocol::ContractError;
    use serde_json::Value;

    match value {
        Value::Object(object) => {
            // Explicit sorting keeps revisions independent of serde_json's map feature flags.
            let mut entries: Vec<_> = object.iter().collect();
            entries.sort_unstable_by_key(|(left, _)| *left);
            bytes.push(b'{');
            for (index, (key, value)) in entries.into_iter().enumerate() {
                if index != 0 {
                    bytes.push(b',');
                }
                serde_json::to_writer(&mut *bytes, key).map_err(|_| ContractError::InvalidInput)?;
                bytes.push(b':');
                canonical_json(value, bytes)?;
            }
            bytes.push(b'}');
        }
        Value::Array(array) => {
            bytes.push(b'[');
            for (index, value) in array.iter().enumerate() {
                if index != 0 {
                    bytes.push(b',');
                }
                canonical_json(value, bytes)?;
            }
            bytes.push(b']');
        }
        _ => serde_json::to_writer(bytes, value).map_err(|_| ContractError::InvalidInput)?,
    }
    Ok(())
}

/// Reference scenarios, not a dynamic registration API.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Scenario {
    /// Block changes the authoritative task requires keeping.
    Preservation,
    /// Keep an operation within the authoritative task.
    TaskScope,
    /// Recommend a recovery point for a modification the task permits.
    Snapshot,
    /// Diagnose abnormal execution state (stuck loop, environment block, need
    /// for human decision) from verified runtime facts; deterministic, not model.
    Diagnosis,
}

/// Evidence provenance retained without promotion to authorization.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Provenance {
    /// Consumer-verified local byte comparison; only asserted in check.
    LocalVerifier,
    /// Unverified report from an external observation source.
    SourceReported,
    /// Copied or generated model content.
    ModelEcho,
}

/// Result of a controlled rebuild comparison, not a model prediction.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RebuildResult {
    /// Retained inputs and generator produced identical bytes.
    Identical,
    /// Existing bytes include results not reproduced by the retained recipe.
    Unique,
    /// No current bytes exist, so no result can be lost.
    Absent,
    /// Comparison could not establish either result.
    Unknown,
}

/// Small typed evidence vocabulary for the reference check path.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(
    tag = "kind",
    content = "parameters",
    rename_all = "snake_case",
    deny_unknown_fields
)]
pub enum EvidenceFact {
    /// Bound byte-comparison evidence.
    Rebuild {
        /// Resource compared by the local verifier.
        resource_id: String,
        /// Comparison outcome.
        result: RebuildResult,
    },
    /// A runtime interruption observed by an external observability source
    /// (e.g. AgentSight) and delivered to the arbiter. The arbiter does not
    /// observe these itself; it consumes them as facts. `count` is the number of
    /// unresolved occurrences in the observation window; a zero count marks a
    /// completed observation that found no interruption of this kind.
    RuntimeInterruption {
        /// Diagnostic category of the interruption.
        category: RuntimeInterruptionKind,
        /// Reported severity, not authenticated.
        severity: InterruptionSeverity,
        /// Unresolved occurrences observed in the window.
        count: u32,
    },
}

/// Diagnostic categories of runtime interruption, neutral across observers.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Hash, Ord, PartialOrd, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RuntimeInterruptionKind {
    /// The agent repeats a failing pattern without progress (stuck loop).
    DeadLoop,
    /// The agent process crashed or disappeared mid-task.
    AgentCrash,
    /// The model backend returned an error.
    ModelError,
    /// The context window overflowed.
    ContextOverflow,
    /// A token limit truncated the response.
    TokenLimit,
    /// The response stream ended prematurely.
    StreamTruncated,
    /// An observed interruption whose source category has no deterministic
    /// diagnosis mapping; it must not be discarded as healthy.
    Unclassified,
}

/// Reported interruption severity, not authenticated.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum InterruptionSeverity {
    /// Critical severity.
    Critical,
    /// High severity.
    High,
    /// Medium severity.
    Medium,
    /// Low severity.
    Low,
}

/// Immutable, bounded material with explicit coverage and lifetime.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Evidence {
    /// Unique reference used by answers and outcomes.
    pub id: String,
    /// Registered source identity.
    pub source_id: String,
    /// Source/collection trust annotation, not a credential.
    pub provenance: Provenance,
    /// Exact task, candidate and policy association.
    pub binding: Binding,
    /// Collection time in the recorded clock domain.
    pub captured_at_ms: u64,
    /// Exclusive validity deadline in the same clock domain.
    pub valid_until_ms: u64,
    /// Typed fact; no executable text or commands.
    pub fact: EvidenceFact,
}

/// Stable, non-sensitive reasons suitable for audit metadata.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum Reason {
    /// All enabled reference checks completed without objection.
    Allowed,
    /// Explicit retention requirement prevents modification.
    Preserved,
    /// The modification warrants a confirmed recovery point before execution.
    NeedsSnapshot,
    /// A declared allowance omits this resource, or a unit judged it out of scope.
    OutsideScope,
    /// No authoritative task was supplied.
    MissingTask,
    /// Required evidence was not supplied.
    MissingEvidence,
    /// Required evidence expired or was collected after the check instant.
    StaleEvidence,
    /// Reports or model echoes cannot prove local reconstruction.
    UntrustedEvidence,
    /// Qualified evidence gives incompatible results.
    ConflictingEvidence,
    /// Supplied material cannot establish the answer.
    Undetermined,
    /// The original event budget is exhausted.
    BudgetExceeded,
    /// The declared evidence budget is exhausted.
    EvidenceBudgetExceeded,
    /// Required coverage is incomplete.
    EvidenceGap,
    /// Diagnosis: execution is healthy, no abnormal state.
    Healthy,
    /// Diagnosis: the same error repeats without progress (stuck loop).
    StuckLoop,
    /// Diagnosis: an environment condition blocks progress (e.g. disk full).
    EnvironmentBlocked,
    /// Diagnosis: progress requires a human decision.
    NeedsHumanDecision,
}

/// A source coverage gap remains visible even when other evidence is available.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EvidenceGap {
    /// Source reporting the gap.
    pub source_id: String,
    /// Reference unit for which material is missing.
    pub scenario: Scenario,
}

/// Original event budget, never renewed by an evaluator.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct Budget {
    /// Event opening time in the recorded clock domain.
    pub opened_at_ms: u64,
    /// Exclusive event deadline.
    pub deadline_ms: u64,
    /// Evidence item limit, at most the protocol maximum.
    pub max_evidence_items: usize,
    /// Serialized UTF-8 evidence-array limit.
    pub max_evidence_bytes: usize,
}

/// Closed reference answer vocabulary; models cannot produce actions.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum AnswerValue {
    /// No objection from this unit.
    Allow,
    /// Explicit retention constraint.
    Preserve,
    /// Permitted modification requires protection.
    NeedsSnapshot,
    /// Outside explicit task scope.
    OutsideScope,
    /// Diagnosis: an abnormal execution state warrants attention (see reason).
    NeedsAttention,
    /// Required judgment could not be formed.
    Unknown,
}

/// Unit result kept separate from the selected action template.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct UnitAnswer {
    /// Reference unit identity.
    pub unit: Scenario,
    /// Typed answer, not an action supplied by a model.
    pub value: AnswerValue,
    /// Integer millionths in 0..=1_000_000; no floating-point coercion.
    pub confidence_ppm: u32,
    /// Non-sensitive explanation code.
    pub reason: Reason,
    /// References into the current frozen evidence only.
    pub evidence_refs: Vec<String>,
}
