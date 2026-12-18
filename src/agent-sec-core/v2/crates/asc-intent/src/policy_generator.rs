//! Orchestrates direct Cedar candidate generation; a candidate is neither an approval nor an
//! installation into an execution backend.
//!
//! 1. task text + shared schema -> model Cedar draft and model-reported unresolved items.
//! 2. draft -> official parser + canonical absolute-path check + Strict
//!    validation -> Cedar artifact.
//! 3. artifact + raw draft + TTL and hash -> unapproved candidate.
//!
//! A draft rejected as an unsupported feature or a non-canonical path becomes
//! `NeedsClarification` carrying its reasons instead of an error; any other failure aborts the
//! run, and every stage stops at the earliest of the caller deadline, the candidate TTL and
//! [`INTENT_BUDGET`].
//!
//! Tasks and single commands only create new candidates; existing policies are neither read nor
//! rewritten, and permission mapping, intersection and execution stay downstream.

use std::time::{Duration, Instant};

use asc_model_client::provider::ModelProvider;
use serde::Serialize;
use sha2::{Digest as _, Sha256};
use thiserror::Error;

use crate::policy_summary::rule_review;
use crate::{
    Artifact, HumanGate, INTENT_BUDGET, IntentError, PolicyDraft, PolicyError, TaskInput,
    confirmation_gaps, human_gates, intent_extraction::generate_policy_draft_after, prepare_policy,
    prepare_task_policy,
};

/// Maximum candidate TTL; it is not the lifetime of an issued grant.
pub const MAX_PROPOSAL_TTL: u32 = 1800;
/// Serialization budget for a complete candidate.
pub const MAX_CANDIDATE_BYTES: usize = 512 * 1024;
/// Direct Cedar candidate protocol version.
pub const CANDIDATE_VERSION: &str = "asc.intent.candidate.v1";
/// Prefix for OS request-policy projection errors.
pub const LAUNCH_VIEW_NOTE: &str = "LAUNCH VIEW:";
/// Prefix for file-view translation rejections from `AgentSight`.
pub const RUNTIME_VIEW_NOTE: &str = "RUNTIME VIEW:";
/// Prefix of the note listing permits that stop for a human before they take effect.
pub const HUMAN_GATE_NOTE: &str = "HUMAN GATE:";
/// Prefix of the note naming which consumers can carry each task requirement.
pub const COVERAGE_NOTE: &str = "COVERAGE:";

/// Built from server identity and clock; matching fields in user JSON are never accepted.
#[derive(Clone, Serialize)]
pub struct ProposalContext {
    pub(crate) task_id: String,
    pub(crate) created_at: i64,
    pub(crate) expires_at: i64,
    #[serde(skip)]
    started: Instant,
    #[serde(skip)]
    ttl: Duration,
}

impl ProposalContext {
    /// Fixes the candidate identity and validity window; never renewed automatically.
    ///
    /// # Errors
    /// Rejects invalid identities, timestamp overflow and TTLs outside 1..=1800.
    pub fn new(task_id: String, created_at: i64, ttl: u32) -> Result<Self, ProposalError> {
        let expires_at = created_at
            .checked_add(i64::from(ttl))
            .ok_or(ProposalError::InvalidContext)?;
        if !stable_id(&task_id) || created_at <= 0 || !(1..=MAX_PROPOSAL_TTL).contains(&ttl) {
            return Err(ProposalError::InvalidContext);
        }
        Ok(Self {
            task_id,
            created_at,
            expires_at,
            started: Instant::now(),
            ttl: Duration::from_secs(u64::from(ttl)),
        })
    }
}

#[derive(Serialize)]
struct CandidateContent {
    format_version: &'static str,
    status: &'static str,
    authorization_required: bool,
    #[serde(flatten)]
    context: ProposalContext,
    artifact: Artifact,
    draft: PolicyDraft,
    notes: Vec<String>,
}

/// A candidate that passed Cedar validation but is not approved; the model may still report
/// unresolved requirements.
#[derive(Serialize)]
pub struct CandidatePolicy {
    #[serde(flatten)]
    content: CandidateContent,
    candidate_hash: String,
}

impl CandidatePolicy {
    /// Validated task policy with the selected subject applied.
    pub fn policy_text(&self) -> &str {
        &self.content.artifact.text
    }

    /// Validated Cedar artifact; it does not prove task completeness.
    pub fn artifact(&self) -> &Artifact {
        &self.content.artifact
    }

    /// Requirements the model reported as unresolved; do not hand them to approval as is.
    pub fn unresolved(&self) -> &[String] {
        self.content.draft.unresolved()
    }

    /// Digest over all serialized content except itself; not a signature.
    pub fn candidate_hash(&self) -> &str {
        &self.candidate_hash
    }
}

/// Candidate generation result; no branch means approval or effect.
#[derive(Serialize)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub enum ProposalOutcome {
    /// A valid Cedar candidate that keeps the raw draft and model-reported issues.
    Candidate {
        /// Unapproved candidate.
        candidate: Box<CandidatePolicy>,
    },
    /// The paths or unsupported policy features need rework; there is no approvable candidate.
    NeedsClarification {
        /// The raw model output is still preserved.
        draft: Box<PolicyDraft>,
        /// Reasons reported by the program checks.
        reasons: Vec<String>,
    },
}

/// Cedar derived for one command; not an approval or an effective permission.
#[derive(Debug, Serialize)]
#[serde(tag = "outcome", rename_all = "snake_case")]
pub enum CommandPolicyOutcome {
    /// Passed the Cedar syntax, path and Strict-type checks; completeness is still unproven.
    Candidate {
        /// Validated Cedar text for the command; an empty string requests no permission.
        policy: String,
        /// Known but uncovered parts, such as an unresolved PATH lookup or script behavior; never
        /// treat them as authorized.
        caveats: Vec<String>,
    },
    /// Required information or expressiveness is missing; no partial policy is returned, so it
    /// cannot be mistaken for a complete request.
    NeedsClarification {
        /// Reasons reported by the model or found by the program checks.
        reasons: Vec<String>,
    },
}

/// Maximum model attempts for one command proposal; a single retry repairs the syntax and
/// Strict-typing mistakes models make often enough that failing the hook is worse.
const COMMAND_ATTEMPTS: u8 = 2;

/// Generates Cedar from a hook command/cwd; it reads no base policy and computes no effective
/// permission.
///
/// Reads no file and runs no command. A file target that requires shell parameter expansion
/// or a model-reported unresolved requirement yields a clarification. Caveats travel with
/// the candidate. For recognized PATH utilities, proposals include a
/// name-scoped launch request when the model describes other actions but omits launch.
/// Syntax, Strict-typing and path-literal rejections are
/// retried once with the local reason; unsupported-policy features are never retried. After the
/// retry a syntax or typing failure is an error, while a persistent path rejection becomes a
/// clarification. Validation proves Cedar syntax and types only, never command completeness or
/// minimality.
///
/// # Errors
/// Returns an error for invalid input or model output, invalid Cedar syntax or types, and
/// timeouts or exceeded limits.
pub fn propose_command(
    provider: &dyn ModelProvider,
    model: &str,
    input: &crate::CommandInput,
    deadline: Instant,
) -> Result<CommandPolicyOutcome, ProposalError> {
    let deadline = deadline.min(Instant::now() + INTENT_BUDGET);
    check_deadline(deadline)?;
    input.validate()?;
    crate::intent_extraction::validate_model(model)?;
    let words = crate::command_files::words(&input.command);
    if words
        .as_deref()
        .is_some_and(crate::command_files::has_parameter_file_target)
    {
        check_deadline(deadline)?;
        return Ok(CommandPolicyOutcome::NeedsClarification {
            reasons: vec![
                "A file target depends on shell parameter expansion. Provide a literal path."
                    .to_owned(),
            ],
        });
    }
    if let Some((policy, caveats)) = words
        .as_deref()
        .and_then(|words| crate::command_files::file_request(words, &input.cwd))
    {
        let artifact = prepare_policy(&policy)?;
        check_deadline(deadline)?;
        return Ok(CommandPolicyOutcome::Candidate {
            policy: artifact.text,
            caveats,
        });
    }
    let path_program = words
        .as_deref()
        .and_then(crate::command_files::path_program);
    let mut attempt = 1;
    let mut rejection: Option<String> = None;
    loop {
        let response = crate::intent_extraction::generate_command_response(
            provider,
            model,
            input,
            deadline,
            rejection.as_deref(),
        )?;
        if !response.unresolved.is_empty() {
            check_deadline(deadline)?;
            return Ok(CommandPolicyOutcome::NeedsClarification {
                reasons: response.unresolved,
            });
        }
        // An empty policy is the answer for a command with no file, process or network action:
        // it grants nothing, so `prepare_policy` admits it and the caveats stay attached.
        match crate::policy_validation::prepare_command_policy(&response.policy, path_program) {
            Ok(artifact) => {
                check_deadline(deadline)?;
                return Ok(CommandPolicyOutcome::Candidate {
                    policy: artifact.text,
                    caveats: response.caveats,
                });
            }
            // A rejected draft is retried once with the local reason, so the model can repair a
            // non-canonical path, a wildcard path literal or a schema mismatch instead of the run
            // terminating on it.
            Err(
                error @ (PolicyError::InvalidPath
                | PolicyError::WildcardLiteral
                | PolicyError::DirectoryScope
                | PolicyError::Syntax
                | PolicyError::Validation),
            ) if attempt < COMMAND_ATTEMPTS => {
                check_deadline(deadline)?;
                rejection = Some(error.to_string());
                attempt += 1;
            }
            // After the single retry, a persistent path rejection describes the command, not a
            // transient mistake, so it becomes a clarification reason rather than an error.
            Err(
                error @ (PolicyError::InvalidPath
                | PolicyError::WildcardLiteral
                | PolicyError::DirectoryScope
                | PolicyError::UnsupportedPolicy),
            ) => {
                check_deadline(deadline)?;
                return Ok(CommandPolicyOutcome::NeedsClarification {
                    reasons: vec![error.to_string()],
                });
            }
            Err(error) => return Err(error.into()),
        }
    }
}

/// Orchestration errors carry no task body or model output.
#[derive(Debug, Error)]
pub enum ProposalError {
    /// The server identity or timestamp is invalid.
    #[error("invalid proposal identity, timestamp or TTL")]
    InvalidContext,
    /// The overall deadline or the candidate TTL expired.
    #[error("proposal deadline exceeded")]
    DeadlineExceeded,
    /// The model call or the response wrapper is invalid.
    #[error("proposal generation failed: {0}")]
    Intent(#[from] IntentError),
    /// Real Cedar validation or candidate encoding failed.
    #[error("proposal validation failed: {0}")]
    Policy(#[from] PolicyError),
}

/// First task draft with its local admission; a rejection the model can repair gets one retry.
///
/// A whole task draft fails on one malformed statement often enough that ending the proposal
/// there is worse than one repair round with the local reason.
fn first_task_draft(
    provider: &dyn ModelProvider,
    model: &str,
    task: &TaskInput,
    deadline: Instant,
) -> Result<(PolicyDraft, Result<Artifact, PolicyError>), ProposalError> {
    let rejection = match generate_policy_draft_after(provider, model, task, deadline, None) {
        Err(IntentError::InvalidDraft) =>
            "return a JSON object with exactly policy (a string) and unresolved (an array of nonempty reason strings)".to_owned(),
        Err(error) => return Err(error.into()),
        Ok(draft) => match prepare_task_policy(draft.policy()) {
            Err(error @ (PolicyError::InvalidPath | PolicyError::WildcardLiteral
                | PolicyError::Syntax | PolicyError::Validation | PolicyError::PrincipalHeaders | PolicyError::Advice
                | PolicyError::TaskProgram)) => error.to_string(),
            Ok(artifact) if !draft.unresolved().is_empty() => {
                check_deadline(deadline)?;
                // An incomplete but valid draft is still useful for review. Only replace it with
                // an admitted answer that has resolved every item; a failed retry should not lose it.
                let reason = "recheck the outstanding requirements. Requirements covered by a broader rule, explicit file prohibitions and per-command startup approvals are expressible. Keep any genuine ambiguity in unresolved";
                if let Ok(retry) = generate_policy_draft_after(provider, model, task, deadline, Some(reason))
                    && retry.unresolved().is_empty()
                    && let Ok(prepared) = prepare_task_policy(retry.policy())
                    && !prepared.text.trim().is_empty()
                {
                    return Ok((retry, Ok(prepared)));
                }
                return Ok((draft, Ok(artifact)));
            }
            prepared => return Ok((draft, prepared)),
        },
    };
    check_deadline(deadline)?;
    let retry = generate_policy_draft_after(provider, model, task, deadline, Some(&rejection))?;
    let prepared = prepare_task_policy(retry.policy());
    Ok((retry, prepared))
}

/// Generates a Cedar candidate directly from a task.
///
/// The model receives the task text only; no file contents are sent and no path metadata is
/// accepted. The draft keeps unresolved items; Strict validation does not prove that task and
/// policy are semantically equivalent. The artifact uses the Subject principal.
///
/// As for command proposals, a draft rejected for its syntax, Strict typing or a path literal is
/// retried once with the local reason. After that retry a syntax or typing failure is an error,
/// while a persistent path rejection becomes a clarification; unsupported-policy features are
/// never retried.
///
/// A draft with unresolved items gets one chance to resolve them, preserving the first admitted
/// draft for review if the retry fails. Consumer compatibility findings travel in the
/// candidate notes. A confirmation that would widen the requested grant needs clarification.
/// Paths are interpreted lexically; the execution boundary resolves filesystem objects.
///
/// # Errors
/// Returns no candidate when input, provider, Cedar syntax/types, budgets or the deadline fail.
pub fn propose_task(
    provider: &dyn ModelProvider,
    model: &str,
    task: &TaskInput,
    context: &ProposalContext,
    deadline: Instant,
) -> Result<ProposalOutcome, ProposalError> {
    propose_task_for_agent(provider, model, task, context, deadline, None)
}

/// Generates a task candidate scoped to the optional agent category.
///
/// # Errors
/// Returns the same errors as [`propose_task`] and rejects invalid agent categories.
pub fn propose_task_for_agent(
    provider: &dyn ModelProvider,
    model: &str,
    task: &TaskInput,
    context: &ProposalContext,
    deadline: Instant,
    agent_type: Option<&str>,
) -> Result<ProposalOutcome, ProposalError> {
    use crate::policy_validation::render_task_artifact;

    if let Some(name) = agent_type {
        crate::validate_task_agent_type(name)?;
    }
    let deadline = deadline
        .min(context.started + context.ttl)
        .min(Instant::now() + INTENT_BUDGET);
    check_deadline(deadline)?;
    let (draft, prepared) = first_task_draft(provider, model, task, deadline)?;
    let admitted_draft = match prepared {
        Ok(artifact) => artifact,
        Err(
            error @ (PolicyError::InvalidPath
            | PolicyError::WildcardLiteral
            | PolicyError::UnsupportedPolicy
            | PolicyError::PrincipalHeaders
            | PolicyError::TaskProgram
            | PolicyError::Advice),
        ) => {
            check_deadline(deadline)?;
            return Ok(ProposalOutcome::NeedsClarification {
                draft: Box::new(draft),
                reasons: vec![error.to_string()],
            });
        }
        Err(error) => return Err(error.into()),
    };
    let widening = confirmation_gaps(&admitted_draft.text)?;
    if !widening.is_empty() {
        check_deadline(deadline)?;
        // Local clarification reasons share the wire limits with model-reported reasons.
        let reasons = if crate::reasons_valid(&widening) {
            widening
        } else {
            vec![
                "Review the confirmation scopes in the original draft before granting access."
                    .into(),
            ]
        };
        return Ok(ProposalOutcome::NeedsClarification {
            draft: Box::new(draft),
            reasons,
        });
    }
    let source = Some(task.text.as_str());
    let artifact = render_task_artifact(&admitted_draft, None, source)?;
    let gates = human_gates(&artifact.text)?;
    let views = crate::policy_validation::consumer_review(&artifact.text)?;
    let mut notes = candidate_notes(&views.launch, &views.protection, &gates, &views.coverage);
    notes.insert(0, rule_review(&artifact.text)?);
    let artifact = match agent_type {
        Some(name) => {
            notes.insert(
                0,
                format!("Agent type: {name:?} applies to every statement."),
            );
            render_task_artifact(&admitted_draft, agent_type, source)?
        }
        None => artifact,
    };
    let payload = CandidateContent {
        format_version: CANDIDATE_VERSION,
        status: "CANDIDATE",
        authorization_required: true,
        context: context.clone(),
        artifact,
        draft,
        notes,
    };
    let candidate_hash = canonical_hash(&payload)?;
    let candidate = CandidatePolicy {
        content: payload,
        candidate_hash,
    };
    if serde_json::to_vec(&candidate)
        .map_err(|_| PolicyError::Encoding)?
        .len()
        > MAX_CANDIDATE_BYTES - 128
    {
        return Err(PolicyError::TooLarge.into());
    }
    check_deadline(deadline)?;
    Ok(ProposalOutcome::Candidate {
        candidate: Box::new(candidate),
    })
}

/// Fixed review notes plus one note per finding a consumer of this revision would trip over.
fn candidate_notes(
    gaps: &[String],
    refused: &[String],
    gates: &[HumanGate],
    coverage: &[String],
) -> Vec<String> {
    let mut notes: Vec<String> = vec![
        "CANDIDATE: not approved, not effective; not connected to enforcement.".into(),
        "Cedar Strict validates syntax and types, not task completeness. Review the policy against the original task; unresolved is model-reported, not a completeness proof.".into(),
        "Default deny without a matching permit; forbid takes precedence. A plain permit does not restrict other policies' allows.".into(),
        "file.read is file-content read, not listing names only.".into(),
        "Path checks here are lexical. The execution backend must resolve links and namespaces and check both rename endpoints.".into(),
        "Scope/Binding, approval, expiry revocation and execution remain downstream; executable access does not grant its sub-operations.".into(),
    ];
    if !gaps.is_empty() {
        notes.push(format!(
            "{LAUNCH_VIEW_NOTE} the OS authorizer rejects this policy: {}.",
            gaps.join("; ")
        ));
    }
    if !refused.is_empty() {
        notes.push(format!(
            "{RUNTIME_VIEW_NOTE} AgentSight rejects this policy's file view: {}.",
            refused.join("; ")
        ));
    }
    if !gates.is_empty() {
        let mut note = format!(
            "{HUMAN_GATE_NOTE} an eligible PDP policy requests confirmation before launching a command with the listed permissions:"
        );
        for gate in gates {
            note.push_str("\n  ");
            note.push_str(&gate.label());
            note.push(' ');
            // Invocation and network approvals may have no file operand.
            if gate.paths.is_empty() {
                note.push_str(&gate.action);
            } else {
                note.push_str(&gate.paths.join(" "));
            }
            note.push_str(" -- ");
            note.push_str(&gate.message);
        }
        notes.push(note);
    }
    if !coverage.is_empty() {
        // One row per requirement and carrier, aligned, so an exported header shows at a glance
        // which execution boundary carries each requirement.
        let mut note = format!(
            "{COVERAGE_NOTE} potential consumers by statement shape. PDP authorization and launch approval require an eligible policy. Sandbox network projection sets the process network mode:"
        );
        for row in coverage {
            note.push_str("\n  ");
            note.push_str(row);
        }
        notes.push(note);
    }
    notes
}

fn check_deadline(deadline: Instant) -> Result<(), ProposalError> {
    if Instant::now() >= deadline {
        Err(ProposalError::DeadlineExceeded)
    } else {
        Ok(())
    }
}

fn stable_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 128
        && id
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || b"._-".contains(&b))
}

fn canonical_hash(value: &impl Serialize) -> Result<String, PolicyError> {
    fn sort(value: &mut serde_json::Value) {
        match value {
            serde_json::Value::Object(fields) => {
                fields.sort_keys();
                for value in fields.values_mut() {
                    sort(value);
                }
            }
            serde_json::Value::Array(values) => {
                for value in values {
                    sort(value);
                }
            }
            _ => {}
        }
    }
    let mut value = serde_json::to_value(value).map_err(|_| PolicyError::Encoding)?;
    sort(&mut value);
    Ok(format!(
        "sha256:{:x}",
        Sha256::digest(serde_json::to_vec(&value).map_err(|_| PolicyError::Encoding)?)
    ))
}
