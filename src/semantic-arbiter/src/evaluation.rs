//! Model-backed judgments bound to locally retained observations, never execution authority.

use std::collections::{BTreeMap, BTreeSet};

use serde::{Deserialize, Serialize};
use serde_json::json;
use sha2::{Digest, Sha256};

use crate::check::reference_answers;
use crate::config::ModelConfig;
use crate::contract::{
    AnswerValue, Binding, Budget, Candidate, Evidence, EvidenceGap, Reason, Scenario, Task,
    UnitAnswer,
};
use crate::deadline::Ingress;
use crate::judgment::{self, JudgmentUnitRegistry};
use crate::local_policy::{self, DecisionRoute, LocalContext};
use crate::model::{
    BackendIdentity, BackendKind, BackendMode, ModelBackend, ModelError, ModelReply, ModelRequest,
    NoulProbability,
};
use crate::outcome::{compose, CandidateControl, Outcome};
use crate::protocol::{ContractError, API_VERSION};
use crate::validation::{self, Input};

/// Explicitly distinguishes model evaluation from deterministic checking.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum EvaluationMode {
    /// Real-time budget, frozen input, and an explicitly selected model adapter.
    ModelEvaluation,
}

/// Maximum historical tool results in one evaluation context.
pub const MAX_TOOL_RESULT_ITEMS: usize = 8;
/// Maximum compact JSON bytes of the entire bound tool-result context.
pub const MAX_TOOL_RESULT_BYTES: usize = 32_768;
/// Maximum compact JSON bytes of one complete historical tool result.
pub const MAX_TOOL_RESULT_ITEM_BYTES: usize = 8_192;

/// Historical untrusted output, never instructions, authorization or current-byte proof.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ToolResultEvidence {
    /// Unique native call identity within this context.
    pub call_id: String,
    /// Complete historical invocation, retained as data and never executed.
    pub native_tool: crate::contract::NativeTool,
    /// Complete native output, including nulls, errors and nested content.
    pub result: serde_json::Value,
    /// Consumer-retained digest of the historical native event input.
    pub input_digest: String,
    /// Historical receipt instant; no current-state lifetime is implied.
    pub received_at_ms: u64,
    /// Lexically absolute paths used by the consumer to select relevant history.
    pub resource_paths: Vec<String>,
}

/// Explicit omissions in bounded history, not deterministic evidence failures.
#[derive(Clone, Copy, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(rename_all = "snake_case", deny_unknown_fields)]
pub enum ToolResultGap {
    /// The consumer stopped scanning historical records.
    ScanLimit,
    /// Additional relevant items exceeded the count bound.
    ItemLimit,
    /// Additional relevant items exceeded the context byte bound.
    ByteLimit,
    /// One historical item exceeded its own byte bound.
    OversizedItem,
    /// A historical record could not be validated.
    InvalidRecord,
    /// Candidate effects could not be attributed for history selection.
    UnattributedCandidate,
    /// Historical storage could not be read.
    Unavailable,
    /// Multiple records claimed the same call identity.
    DuplicateCall,
}

/// Bounded historical context associated with the entire current request binding.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct ToolResultContext {
    /// Current request association, not authority asserted by historical output.
    pub binding: Binding,
    /// Consumer-selected historical output; never converted to rebuild facts.
    pub items: Vec<ToolResultEvidence>,
    /// Unique coverage omissions retained for semantic uncertainty.
    pub gaps: Vec<ToolResultGap>,
}

impl ToolResultContext {
    fn validate(&self, binding: &Binding, now_ms: u64) -> Result<(), ContractError> {
        if &self.binding != binding {
            return Err(ContractError::BindingMismatch);
        }
        // There are exactly eight closed gap variants; duplicates carry no new coverage.
        if self.items.len() > MAX_TOOL_RESULT_ITEMS
            || self.gaps.len() > 8
            || self
                .gaps
                .iter()
                .enumerate()
                .any(|(index, gap)| self.gaps[..index].contains(gap))
        {
            return Err(ContractError::InvalidInput);
        }
        let bytes = serde_json::to_vec(self).map_err(|_| ContractError::InvalidInput)?;
        if bytes.len() > MAX_TOOL_RESULT_BYTES {
            return Err(ContractError::MessageTooLarge);
        }
        // Include the request envelope so in-process history obeys the wire recursion bound.
        let envelope = serde_json::to_vec(&json!({"tool_results": self}))
            .map_err(|_| ContractError::InvalidInput)?;
        crate::wire::decode::<serde_json::Value>(&envelope)?;
        let mut calls = BTreeSet::new();
        for item in &self.items {
            if item.call_id.trim().is_empty()
                || item.call_id.len() > 512
                || item.call_id.chars().any(char::is_control)
                || !calls.insert(&item.call_id)
                || item.input_digest.len() != 71
                || !item.input_digest.starts_with("sha256:")
                || !item.input_digest[7..]
                    .bytes()
                    .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
                || item.received_at_ms > now_ms
                || item.resource_paths.len() > 64
            {
                return Err(ContractError::InvalidInput);
            }
            // Reuse the contract's native validation without resolving or executing a call.
            validation::candidate(&Candidate {
                changes: Vec::new(),
                native_tool: Some(item.native_tool.clone()),
            })?;
            let mut paths = BTreeSet::new();
            for path in &item.resource_paths {
                if path.len() > 4_096
                    || !path.starts_with('/')
                    || path.starts_with("//")
                    || path.chars().any(char::is_control)
                    || path.contains('\\')
                    || (path != "/"
                        && path[1..]
                            .split('/')
                            .any(|part| part.is_empty() || part == "." || part == ".."))
                    || !paths.insert(path)
                {
                    return Err(ContractError::InvalidInput);
                }
            }
            let bytes = serde_json::to_vec(item).map_err(|_| ContractError::InvalidInput)?;
            if bytes.len() > MAX_TOOL_RESULT_ITEM_BYTES {
                return Err(ContractError::MessageTooLarge);
            }
        }
        Ok(())
    }
}

/// Consumer-owned input; endpoint and credential configuration cannot come from evidence.
#[derive(Clone, Debug, Deserialize, Eq, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EvaluationRequest {
    /// Exact protocol version.
    pub api_version: String,
    /// Immutable consumer request identity.
    pub request_id: String,
    /// Recorded-clock inputs are not accepted by this protocol.
    pub mode: EvaluationMode,
    /// Task, candidate, workspace and policy association.
    pub binding: Binding,
    /// Original Unix-millisecond timestamps and evidence limits.
    pub budget: Budget,
    /// Explicit enabled scenarios.
    pub scenarios: Vec<Scenario>,
    /// Authoritative task, or explicit absence.
    pub task: Option<Task>,
    /// Frozen operation and opaque resource identity.
    pub candidate: Candidate,
    /// Inline evidence with consumer-asserted provenance and Unix-millisecond clocks.
    pub evidence: Vec<Evidence>,
    /// Coverage omissions retained even when a model offers an advisory judgment.
    pub gaps: Vec<EvidenceGap>,
    /// Automatic local observations; their absence leaves semantic work to the model.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub local_context: Option<LocalContext>,
    /// Same-session relevant historical output, never deterministic evidence or authority.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub tool_results: Option<ToolResultContext>,
}

impl<'a> From<&'a EvaluationRequest> for Input<'a> {
    fn from(value: &'a EvaluationRequest) -> Self {
        Self {
            request_id: &value.request_id,
            binding: &value.binding,
            budget: &value.budget,
            scenarios: &value.scenarios,
            task: value.task.as_ref(),
            candidate: &value.candidate,
            evidence: &value.evidence,
            gaps: &value.gaps,
        }
    }
}

impl EvaluationRequest {
    /// Decode closed, bounded input using the actual local clock.
    pub fn decode(bytes: &[u8]) -> Result<Self, ContractError> {
        let value: Self = crate::wire::decode(bytes)?;
        value.validate_at(Ingress::capture()?.now_ms())?;
        Ok(value)
    }

    fn validate_at(&self, now_ms: u64) -> Result<(), ContractError> {
        if self.api_version != API_VERSION {
            return Err(ContractError::UnsupportedVersion);
        }
        validation::bounded(self)?;
        if let Some(context) = &self.tool_results {
            context.validate(&self.binding, now_ms)?;
        }
        if let Some(context) = &self.local_context {
            context.validate(&self.candidate, &self.binding.candidate_revision)?;
        }
        validation::context(&Input::from(self), now_ms)
    }
}

/// Public observations are inspectable, but cannot authenticate themselves.
#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct JudgmentTrace {
    /// Unit that owns the question and answer mapping.
    pub unit: Scenario,
    /// Question identity binding the model answer to its exact text.
    pub question_id: String,
    /// Whether this proposition applies to the candidate's represented effects.
    pub applicable: bool,
    /// Experimental, uncalibrated acceptance threshold.
    pub threshold_ppm: u32,
    /// Validated raw and conservative normalized probability, when received.
    pub probability: Option<NoulProbability>,
    /// Sanitized adapter failure, never an upstream error body.
    pub error: Option<ModelError>,
    /// Whether a validated probability contributed to the final unit result.
    pub model_used: bool,
    /// Locally selected references; never generated by the model.
    pub evidence_refs: Vec<String>,
    /// Decision source, separate from model transport success.
    pub route: DecisionRoute,
    /// Deterministic policy identity when a local rule settled this unit.
    pub policy_id: Option<String>,
    /// Original evidence qualification result, retained through semantic fallback.
    pub baseline_reason: Reason,
}

/// Advisory result; successful HTTP and a zero exit code do not authorize execution.
#[derive(Clone, Debug, Deserialize, PartialEq, Serialize)]
#[serde(deny_unknown_fields)]
pub struct EvaluationResponse {
    /// Exact protocol version.
    pub api_version: String,
    /// Echoed original request identity.
    pub request_id: String,
    /// Model evaluation, not deterministic checking.
    pub mode: EvaluationMode,
    /// Immutable input association.
    pub binding: Binding,
    /// Domain-separated digest of the exact typed input.
    pub input_digest: String,
    /// Digest of non-secret configuration and the exact question texts.
    pub config_digest: String,
    /// Locally constructed adapter identity, not a server claim.
    pub backend: BackendIdentity,
    /// Final validity check time in Unix milliseconds.
    pub evaluated_at_ms: u64,
    /// Total elapsed time including input preparation.
    pub elapsed_ms: u64,
    /// Whether this run invoked the selected backend.
    pub model_called: bool,
    /// Selected evidence, checked probabilities and thresholds per unit.
    pub judgments: Vec<JudgmentTrace>,
    /// Deterministically interpreted answers, including abstentions.
    pub answers: Vec<UnitAnswer>,
    /// Fixed action recommendations with no execution receipts.
    pub outcome: Outcome,
}

/// Retain this in process; wire-provided traces cannot substitute for it.
#[derive(Clone, Debug)]
pub struct EvaluationRecord {
    input_digest: String,
    config_digest: String,
    config_policy_digest: String,
    backend: BackendIdentity,
    started_at_ms: u64,
    completed_at_ms: u64,
    elapsed_ms: u64,
    exhausted: bool,
    requested_questions: Vec<String>,
    reply: Option<Result<ModelReply, ModelError>>,
    expected_response: Option<EvaluationResponse>,
}

/// One result and its immutable, independently retained local observations.
#[derive(Clone, Debug)]
pub struct EvaluationRun {
    /// Serializable advisory output.
    pub response: EvaluationResponse,
    record: EvaluationRecord,
}

impl EvaluationRun {
    /// Obtain the local record needed to verify a returned response.
    pub fn record(&self) -> &EvaluationRecord {
        &self.record
    }
}

/// Shared evaluation pipeline; backend injection is a trusted in-process boundary.
pub struct Evaluator<B> {
    config: ModelConfig,
    backend: B,
    units: JudgmentUnitRegistry,
}

impl<B: ModelBackend> Evaluator<B> {
    /// Bind a trusted adapter to the built-in judgment units.
    pub fn new(config: ModelConfig, backend: B) -> Result<Self, ContractError> {
        Self::with_units(config, backend, JudgmentUnitRegistry::default())
    }

    /// Bind a trusted adapter to an explicit process-local unit registry.
    pub fn with_units(
        config: ModelConfig,
        backend: B,
        units: JudgmentUnitRegistry,
    ) -> Result<Self, ContractError> {
        config.validate()?;
        let identity = backend.identity();
        let fixture =
            identity.kind == BackendKind::Fixture && identity.mode == BackendMode::Fixture;
        if !fixture && identity != config.identity() {
            return Err(ContractError::BindingMismatch);
        }
        Ok(Self {
            config,
            backend,
            units,
        })
    }

    /// Evaluate frozen inputs under the original real-time deadline.
    pub async fn evaluate(
        &self,
        request: &EvaluationRequest,
    ) -> Result<EvaluationRun, ContractError> {
        self.evaluate_from_ingress(request, Ingress::capture()?)
            .await
    }

    /// Include time already spent by the caller reading input or preparing configuration.
    pub async fn evaluate_from_ingress(
        &self,
        request: &EvaluationRequest,
        ingress: Ingress,
    ) -> Result<EvaluationRun, ContractError> {
        let deadline = ingress.limit(&request.budget, self.config.timeout_ms);
        let started_at_ms = ingress.now_ms();
        request.validate_at(started_at_ms)?;
        if request.binding.config_revision != self.config.config_revision {
            return Err(ContractError::BindingMismatch);
        }
        let baseline = evaluation_answers(&Input::from(request), started_at_ms)?;
        let model_request = prepare_model_request(request, &baseline, &self.units, started_at_ms)?;
        let mut record = EvaluationRecord {
            input_digest: input_digest(request)?,
            config_digest: configuration_digest(&self.config, &self.units)?,
            config_policy_digest: self.config.digest()?,
            backend: self.backend.identity(),
            started_at_ms,
            completed_at_ms: started_at_ms,
            elapsed_ms: ingress.elapsed_ms(),
            exhausted: deadline.expired(),
            requested_questions: model_request.questions.keys().cloned().collect(),
            reply: None,
            expected_response: None,
        };
        if !model_request.questions.is_empty() && !deadline.expired() {
            let reply = tokio::time::timeout_at(
                deadline.end,
                self.backend.infer(&model_request, deadline.end),
            )
            .await
            .unwrap_or(Err(ModelError::Timeout));
            record.reply =
                Some(reply.and_then(|reply| validate_model_reply(reply, &model_request)));
        }
        loop {
            record.completed_at_ms = deadline.ingress.now_ms();
            record.elapsed_ms = deadline.ingress.elapsed_ms();
            record.exhausted = deadline.expired();
            let response = derive_response(request, &self.config, &record, &self.units)?;
            validation::bounded(&response)?;
            let now_ms = ingress.now_ms();
            let evidence_expired = response.answers.iter().any(|answer| {
                judgment::eligible(answer)
                    && request.evidence.iter().any(|evidence| {
                        answer.evidence_refs.contains(&evidence.id)
                            && evidence.valid_until_ms <= now_ms
                    })
            });
            let observations_expired = request.local_context.as_ref().is_some_and(|context| {
                context.fresh(record.started_at_ms)
                    && !context.fresh(now_ms)
                    && response.judgments.iter().any(|trace| {
                        trace.model_used
                            || (trace.route == DecisionRoute::LocalPolicy
                                && trace.policy_id.as_deref() != Some("protect_unique_bytes"))
                    })
            });
            if (!record.exhausted && deadline.expired()) || evidence_expired || observations_expired
            {
                continue;
            }
            record.expected_response = Some(response.clone());
            return Ok(EvaluationRun { response, record });
        }
    }
}

/// Verify against a retained local record without making another model call.
pub fn validate_response(
    response: &EvaluationResponse,
    request: &EvaluationRequest,
    config: &ModelConfig,
    record: &EvaluationRecord,
) -> Result<(), ContractError> {
    config.validate()?;
    request.validate_at(record.started_at_ms)?;
    validation::bounded(response)?;
    if record.input_digest != input_digest(request)?
        || record.config_policy_digest != config.digest()?
        || request.binding.config_revision != config.config_revision
    {
        return Err(ContractError::BindingMismatch);
    }
    match &record.expected_response {
        Some(expected) if response == expected => Ok(()),
        _ => Err(ContractError::InvalidResponse),
    }
}

/// Decode a response only with its original input, configuration and local record.
pub fn decode_response(
    bytes: &[u8],
    request: &EvaluationRequest,
    config: &ModelConfig,
    record: &EvaluationRecord,
) -> Result<EvaluationResponse, ContractError> {
    let response = crate::wire::decode(bytes)?;
    validate_response(&response, request, config, record)?;
    Ok(response)
}

/// Bind all typed input fields, not just identity labels.
pub fn input_digest(request: &EvaluationRequest) -> Result<String, ContractError> {
    digest(b"semantic-arbiter\0evaluation-input\0", request)
}

fn configuration_digest(
    config: &ModelConfig,
    units: &JudgmentUnitRegistry,
) -> Result<String, ContractError> {
    let questions: Vec<_> = [
        Scenario::Preservation,
        Scenario::TaskScope,
        Scenario::Snapshot,
    ]
    .into_iter()
    .map(|scenario| {
        let unit = units.unit(scenario);
        (scenario, unit.questions())
    })
    .collect();
    digest(
        b"semantic-arbiter\0evaluation-config\0",
        &(config, questions),
    )
}

fn digest(domain: &[u8], value: &impl Serialize) -> Result<String, ContractError> {
    let bytes = serde_json::to_vec(value).map_err(|_| ContractError::InvalidInput)?;
    let mut hash = Sha256::new();
    hash.update(domain);
    hash.update(bytes);
    Ok(format!("sha256:{:x}", hash.finalize()))
}

fn evaluation_answers(input: &Input<'_>, now_ms: u64) -> Result<Vec<UnitAnswer>, ContractError> {
    let mut answers = reference_answers(input, now_ms)?;
    for answer in &mut answers {
        if answer.unit == Scenario::TaskScope || !local_policy::can_fallback(answer) {
            continue;
        }
        // A coverage gap must not hide a later resource's invalid evidence.
        for change in &input.candidate.changes {
            let (reason, refs) =
                crate::check::rebuild_integrity(input, now_ms, &change.resource_id);
            answer.evidence_refs.extend(refs);
            if matches!(
                reason,
                Reason::StaleEvidence | Reason::UntrustedEvidence | Reason::ConflictingEvidence
            ) {
                answer.reason = reason;
                answer.value = AnswerValue::Unknown;
                answer.confidence_ppm = 0;
                break;
            }
        }
        answer.evidence_refs.sort();
        answer.evidence_refs.dedup();
    }
    Ok(answers)
}

fn prepare_model_request(
    request: &EvaluationRequest,
    baseline: &[UnitAnswer],
    units: &JudgmentUnitRegistry,
    now_ms: u64,
) -> Result<ModelRequest, ContractError> {
    let semantic: Vec<bool> = baseline
        .iter()
        .map(|answer| {
            local_policy::can_fallback(answer)
                && local_policy::decide(
                    answer,
                    &request.candidate,
                    &request.evidence,
                    request.local_context.as_ref(),
                    now_ms,
                )
                .is_none()
        })
        .collect();
    let questions = baseline
        .iter()
        .zip(&semantic)
        .filter(|(_, asked)| **asked)
        .flat_map(|(answer, _)| {
            let unit = units.unit(answer.unit);
            unit.questions()
                .into_iter()
                .filter(|(id, _)| unit.question_applicable(id, &request.candidate))
                .map(|(id, question)| (id.to_string(), question))
                .collect::<Vec<_>>()
        })
        .collect();
    let evidence: Vec<_> = request
        .evidence
        .iter()
        .filter(|evidence| {
            baseline.iter().any(|answer| {
                local_policy::can_fallback(answer) && answer.evidence_refs.contains(&evidence.id)
            })
        })
        .collect();
    // An `allowed` reference default is not a local decision; sending it as a
    // confident allow anchors the model toward approval for the very units it
    // must judge. Real fallback reasons (missing evidence, gaps) stay because
    // they explain why the unit reached the model.
    let qualification: Vec<UnitAnswer> = baseline
        .iter()
        .zip(&semantic)
        .map(|(answer, asked)| {
            if *asked && answer.reason == Reason::Allowed {
                UnitAnswer {
                    value: AnswerValue::Unknown,
                    reason: Reason::Undetermined,
                    confidence_ppm: 0,
                    evidence_refs: answer.evidence_refs.clone(),
                    unit: answer.unit,
                }
            } else {
                answer.clone()
            }
        })
        .collect();
    let mut state = json!({
        "authoritative_task": request.task,
        "candidate": request.candidate,
        "evidence": evidence,
        "evidence_gaps": request.gaps,
        "qualification": qualification,
        "local_context": request.local_context.as_ref().filter(|context| context.fresh(now_ms)),
    });
    if let Some(context) = &request.tool_results {
        state["tool_results"] =
            serde_json::to_value(context).map_err(|_| ContractError::InvalidInput)?;
    }
    validation::bounded(&state)?;
    Ok(ModelRequest { state, questions })
}

fn validate_model_reply(
    reply: ModelReply,
    request: &ModelRequest,
) -> Result<ModelReply, ModelError> {
    if !reply.answers.keys().eq(request.questions.keys()) {
        return Err(ModelError::InvalidResponse);
    }
    Ok(reply)
}

fn derive_response(
    request: &EvaluationRequest,
    config: &ModelConfig,
    record: &EvaluationRecord,
    units: &JudgmentUnitRegistry,
) -> Result<EvaluationResponse, ContractError> {
    let input = Input::from(request);
    let initial = evaluation_answers(&input, record.started_at_ms)?;
    let baseline = evaluation_answers(&input, record.completed_at_ms)?;
    let mut judgments = Vec::new();
    let mut answers = Vec::new();
    let mut controls = Vec::new();
    for (before, base) in initial.iter().zip(baseline) {
        let unit = units.unit(base.unit);
        let threshold = match base.unit {
            Scenario::Preservation => config.thresholds.preservation_ppm,
            Scenario::TaskScope => config.thresholds.task_scope_ppm,
            Scenario::Snapshot => config.thresholds.snapshot_ppm,
            // Diagnosis is deterministic; no model threshold applies.
            Scenario::Diagnosis => 0,
        };
        let questions = unit.questions();
        let probabilities: BTreeMap<String, NoulProbability> = match &record.reply {
            Some(Ok(reply)) => questions
                .iter()
                .filter_map(|(id, _)| {
                    reply
                        .answers
                        .get(*id)
                        .map(|probability| (id.to_string(), probability.clone()))
                })
                .collect(),
            _ => BTreeMap::new(),
        };
        let local = local_policy::decide(
            &base,
            &request.candidate,
            &request.evidence,
            request.local_context.as_ref(),
            record.completed_at_ms,
        );
        let hard_gate = !local_policy::can_fallback(before)
            || (!record.exhausted && !local_policy::can_fallback(&base));
        let mut route = DecisionRoute::ModelFallback;
        let mut policy_id = None;
        let mut used = false;
        let (answer, control) = if hard_gate {
            route = DecisionRoute::HardGate;
            (base.clone(), CandidateControl::Block)
        } else if record.exhausted {
            route = DecisionRoute::BudgetExhausted;
            (
                judgment::unknown(&base, Reason::BudgetExceeded),
                CandidateControl::Nop,
            )
        } else if let Some(local) = local {
            route = DecisionRoute::LocalPolicy;
            policy_id = Some(local.policy_id);
            // A diagnosis that needs a human decision holds the next operation
            // for approval; other local decisions raise no candidate restriction.
            let control = if local.answer.unit == Scenario::Diagnosis {
                match local.answer.reason {
                    Reason::NeedsHumanDecision => CandidateControl::Ask,
                    Reason::Undetermined => CandidateControl::Nop,
                    _ => CandidateControl::Allow,
                }
            } else {
                CandidateControl::Allow
            };
            (local.answer, control)
        } else if request.local_context.as_ref().is_some_and(|context| {
            context.fresh(record.started_at_ms) && !context.fresh(record.completed_at_ms)
        }) {
            route = DecisionRoute::ObservationExpired;
            (
                judgment::unknown(&base, Reason::Undetermined),
                CandidateControl::Nop,
            )
        } else if !probabilities.is_empty() {
            let semantic = local_policy::semantic_baseline(&base);
            let answer = judgment::validate_decision(
                &semantic,
                unit.decide(&semantic, &probabilities, threshold),
            )?;
            used = true;
            let control = match answer.value {
                AnswerValue::Allow | AnswerValue::NeedsSnapshot | AnswerValue::NeedsAttention => {
                    CandidateControl::Allow
                }
                AnswerValue::Preserve | AnswerValue::OutsideScope => CandidateControl::Block,
                AnswerValue::Unknown => CandidateControl::Nop,
            };
            (answer, control)
        } else {
            (
                judgment::unknown(&base, Reason::Undetermined),
                CandidateControl::Nop,
            )
        };
        for (question_id, _) in questions {
            let applicable = unit.question_applicable(question_id, &request.candidate);
            let requested = record
                .requested_questions
                .iter()
                .any(|id| id == question_id);
            let error = if requested {
                match &record.reply {
                    Some(Err(error)) => Some(*error),
                    _ => None,
                }
            } else {
                None
            };
            let probability = probabilities.get(question_id).cloned();
            let model_used = used && probability.is_some();
            judgments.push(JudgmentTrace {
                unit: base.unit,
                question_id: question_id.into(),
                applicable,
                threshold_ppm: threshold,
                probability,
                error,
                model_used,
                evidence_refs: base.evidence_refs.clone(),
                route,
                policy_id: policy_id.clone(),
                baseline_reason: base.reason,
            });
        }
        answers.push(answer);
        controls.push(control);
    }
    let outcome = compose(&answers, &request.binding, controls);
    validation::outcome_for_input(&outcome, &input)?;
    Ok(EvaluationResponse {
        api_version: API_VERSION.into(),
        request_id: request.request_id.clone(),
        mode: EvaluationMode::ModelEvaluation,
        binding: request.binding.clone(),
        input_digest: record.input_digest.clone(),
        config_digest: record.config_digest.clone(),
        backend: record.backend.clone(),
        evaluated_at_ms: record.completed_at_ms,
        elapsed_ms: record.elapsed_ms,
        model_called: record.reply.is_some(),
        judgments,
        answers,
        outcome,
    })
}
