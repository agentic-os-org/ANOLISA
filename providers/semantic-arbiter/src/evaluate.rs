//! Persist model-bound input before network I/O; expose only advisory local results.

use std::collections::{BTreeMap, BTreeSet};
use std::future::Future;
use std::pin::Pin;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use semantic_arbiter::contract::{Candidate, EvidenceGap, NativeTool, Scenario};
use semantic_arbiter::deadline::Ingress;
use semantic_arbiter::evaluation::{
    validate_response, EvaluationRequest, Evaluator, ToolResultContext, ToolResultEvidence,
    ToolResultGap, MAX_TOOL_RESULT_BYTES, MAX_TOOL_RESULT_ITEMS, MAX_TOOL_RESULT_ITEM_BYTES,
};
use semantic_arbiter::evidence::{EvidenceRequest, EvidenceSourceRegistry};
use semantic_arbiter::model::{
    http::HttpBackend, BackendIdentity, ModelBackend, ModelError, ModelReply, ModelRequest,
};
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::time::Instant;

use crate::verifier::{GitRebuildSource, SOURCE_ID};
use crate::{config::Config, mapping, observation, session, signals, storage::Record};

struct RecordingBackend {
    config: semantic_arbiter::config::ModelConfig,
    record: Arc<Record>,
    recording_failed: Arc<AtomicBool>,
}

struct PendingReply<'a> {
    backend: &'a RecordingBackend,
    completed: bool,
}

impl Drop for PendingReply<'_> {
    fn drop(&mut self) {
        // Evaluator timeout can cancel the wrapper before its own timeout fires.
        // Persist that sanitized failure unless the process itself was killed.
        if !self.completed
            && self
                .backend
                .record
                .save(
                    "model_result",
                    &json!({"status":"error","error":ModelError::Timeout}),
                )
                .is_err()
        {
            self.backend.recording_failed.store(true, Ordering::Relaxed);
        }
    }
}

impl ModelBackend for RecordingBackend {
    fn identity(&self) -> BackendIdentity {
        self.config.identity()
    }

    fn infer<'a>(
        &'a self,
        request: &'a ModelRequest,
        deadline: Instant,
    ) -> Pin<Box<dyn Future<Output = Result<ModelReply, ModelError>> + Send + 'a>> {
        Box::pin(async move {
            if self.record.save("model_request", &json!({
                "backend": self.identity(), "state": request.state, "questions": request.questions
            })).is_err() {
                self.recording_failed.store(true, Ordering::Relaxed);
                return Err(ModelError::InvalidResponse);
            }
            let mut pending = PendingReply {
                backend: self,
                completed: false,
            };
            let result = match HttpBackend::from_env(&self.config) {
                Ok(backend) => tokio::time::timeout_at(deadline, backend.infer(request, deadline))
                    .await
                    .unwrap_or(Err(ModelError::Timeout)),
                Err(error) => Err(error),
            };
            pending.completed = true;
            let observed = match &result {
                Ok(reply) => json!({"status":"parsed", "reply":reply}),
                Err(error) => json!({"status":"error", "error":error}),
            };
            if self.record.save("model_result", &observed).is_err() {
                self.recording_failed.store(true, Ordering::Relaxed);
                return Err(ModelError::InvalidResponse);
            }
            result
        })
    }
}

/// Advisory recommendation surfaced to AW when the step requests a decision.
pub(crate) struct Advisory {
    pub decision: &'static str,
    pub obligations: Vec<Value>,
}

/// Maps the composed outcome to the AW decision vocabulary. An absent judgment
/// (nop) abstains and, per protocol, cannot request obligations.
fn advisory(response: &Value) -> Advisory {
    let decision = match response["outcome"]["control"]["candidate"].as_str() {
        Some("allow") => "allow",
        Some("ask") => "ask",
        Some("block") => "block",
        _ => "abstain",
    };
    let obligations = if decision == "abstain" {
        vec![]
    } else {
        response["outcome"]["obligations"]
            .as_array()
            .map_or(vec![], |items| {
                items
                    .iter()
                    .filter_map(|o| o.get("action").cloned())
                    .collect()
            })
    };
    Advisory {
        decision,
        obligations,
    }
}

pub(crate) async fn invoke(
    request: &Value,
    config: Config,
    ingress: Ingress,
) -> (&'static str, Option<Advisory>) {
    if request["event"]["name"] == "input.submit" {
        return (session::capture(request, &config, ingress), None);
    }
    let budget = match mapping::budget(request, &config, ingress) {
        Ok(budget) => budget,
        Err(code) => return (code, None),
    };
    let deadline = ingress.deadline_at(budget.deadline_ms, config.model.timeout_ms);
    let event_name = if request["event"]["name"] == "tool.after" {
        "tool.after"
    } else {
        "tool.before"
    };
    // A call without a valid scoped session is still retained, in the unbound log.
    let session = mapping::context(request, &config, event_name).ok();
    let record = match Record::create(&config, session.as_deref(), deadline) {
        Ok(record) => Arc::new(record),
        Err(code) => return (code, None),
    };
    if let Err(code) = record.save("input", &json!({
        "mode":"private_local_shadow", "filesystem_attested":false,
        "aw_request":request, "ingress_unix_ms":ingress.now_ms().saturating_sub(ingress.elapsed_ms())
    })) { return (code, None); }
    if event_name == "tool.after" {
        let (status, code) = match capture_tool_result(request, &config, ingress, &record) {
            Ok(()) => ("captured", "tool_result_captured"),
            Err("record_write_failed") => ("skipped", "record_write_failed"),
            Err(code) => ("uncovered", code),
        };
        return match record.save(
            "result",
            &json!({"status":status,"code":code,"evaluation":null}),
        ) {
            Ok(()) => (code, None),
            Err(error) => (error, None),
        };
    }
    let result = run(request, config, ingress, record.clone()).await;
    let (status, code, response) = match result {
        Ok(response) => ("evaluated", "shadow_evaluated", Some(response)),
        Err(code) => (
            if [
                "context_mismatch",
                "missing_identity",
                "unmapped_tool",
                "unsupported_input",
                "unmapped_resource",
                "unsupported_operation",
                "oversized_candidate",
                "candidate_invalid",
                "task_unavailable",
                "task_too_large",
            ]
            .contains(&code)
            {
                "uncovered"
            } else {
                "skipped"
            },
            code,
            None,
        ),
    };
    let recommendation = response.as_ref().map(advisory);
    match record.save(
        "result",
        &json!({"status":status,"code":code,"evaluation":response}),
    ) {
        Ok(()) => (code, recommendation),
        Err(error) => (error, None),
    }
}

fn capture_tool_result(
    request: &Value,
    config: &Config,
    ingress: Ingress,
    record: &Record,
) -> Result<(), &'static str> {
    let session_id = mapping::context(request, config, "tool.after")?;
    let tool = &request["event"]["tool"];
    let call_id = tool["call_id"]
        .as_str()
        .filter(|id| !id.trim().is_empty())
        .ok_or("missing_identity")?;
    let name = tool["native_name"].as_str().ok_or("unmapped_tool")?;
    record.save(
        "tool_result",
        &json!({
            "call_id":call_id,
            "native_tool":{"name":name,"input":tool["input"]},
            "result":tool["result"],
            "input_digest":request["input_digest"],
            "received_at_ms":ingress.now_ms(),
            "session_id":session_id,
            "workspace_id":config.workspace_id,
            "workspace_path":config.workspace_path
        }),
    )
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CapturedToolResult {
    call_id: String,
    native_tool: NativeTool,
    result: Value,
    input_digest: String,
    received_at_ms: u64,
    session_id: String,
    workspace_id: String,
    workspace_path: String,
}

fn history_gap(context: &mut ToolResultContext, gap: ToolResultGap) {
    if !context.gaps.contains(&gap) {
        context.gaps.push(gap);
    }
}

fn collect_tool_results(
    request: &Value,
    evaluation: &EvaluationRequest,
    config: &Config,
    ingress: Ingress,
    record: &Record,
) -> Result<Option<ToolResultContext>, &'static str> {
    let mut context = ToolResultContext {
        binding: evaluation.binding.clone(),
        items: vec![],
        gaps: vec![],
    };
    let (bytes, clipped) = match record.tool_result_log() {
        Ok(log) => log,
        Err("budget_exceeded") => return Err("budget_exceeded"),
        Err(_) => {
            history_gap(&mut context, ToolResultGap::Unavailable);
            return Ok(Some(context));
        }
    };
    if clipped {
        history_gap(&mut context, ToolResultGap::ScanLimit);
    }
    let Some(candidate_tool) = evaluation.candidate.native_tool.as_ref() else {
        history_gap(&mut context, ToolResultGap::UnattributedCandidate);
        return Ok(Some(context));
    };
    let candidate_paths = mapping::tool_paths(candidate_tool, config);
    let cutoff = ingress.now_ms().saturating_sub(ingress.elapsed_ms());
    let mut completed = BTreeSet::new();
    let mut seen: BTreeMap<String, ToolResultEvidence> = BTreeMap::new();
    let mut conflicting = BTreeSet::new();
    let mut lines = bytes.rsplit(|byte| *byte == b'\n');
    if lines.next().is_some_and(|tail| !tail.is_empty()) {
        history_gap(&mut context, ToolResultGap::InvalidRecord);
    }
    for line in lines.filter(|line| !line.is_empty()) {
        if ingress.expired(&evaluation.budget, config.model.timeout_ms) {
            return Err("budget_exceeded");
        }
        let row: Value = match serde_json::from_slice(line) {
            Ok(row) => row,
            Err(_) => {
                history_gap(&mut context, ToolResultGap::InvalidRecord);
                continue;
            }
        };
        let Some(call) = row["call"].as_str() else {
            history_gap(&mut context, ToolResultGap::InvalidRecord);
            continue;
        };
        if row["stage"] == "result"
            && row["data"]["status"] == "captured"
            && row["data"]["code"] == "tool_result_captured"
        {
            completed.insert(call.to_owned());
            continue;
        }
        if row["stage"] != "tool_result" {
            continue;
        }
        if !completed.remove(call) {
            history_gap(&mut context, ToolResultGap::InvalidRecord);
            continue;
        }
        let source: CapturedToolResult = match serde_json::from_value(row["data"].clone()) {
            Ok(source) => source,
            Err(_) => {
                history_gap(&mut context, ToolResultGap::InvalidRecord);
                continue;
            }
        };
        if source.session_id != evaluation.binding.session_id {
            history_gap(&mut context, ToolResultGap::InvalidRecord);
            continue;
        }
        if source.workspace_id != config.workspace_id
            || source.workspace_path != config.workspace_path
            || source.received_at_ms > cutoff
            || request["event"]["tool"]["call_id"] == source.call_id
        {
            continue;
        }
        if source.call_id.trim().is_empty()
            || source.call_id.len() > 512
            || source.call_id.chars().any(char::is_control)
            || source.input_digest.len() != 71
            || !source.input_digest.starts_with("sha256:")
            || !source.input_digest[7..]
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        {
            history_gap(&mut context, ToolResultGap::InvalidRecord);
            continue;
        }
        if semantic_arbiter::contract::candidate_revision(&Candidate {
            changes: vec![],
            native_tool: Some(source.native_tool.clone()),
        })
        .is_err()
        {
            history_gap(&mut context, ToolResultGap::InvalidRecord);
            continue;
        }
        let resource_paths = mapping::tool_paths(&source.native_tool, config);
        if resource_paths.iter().any(|path| path.len() > 4096) {
            history_gap(&mut context, ToolResultGap::InvalidRecord);
            continue;
        }
        let related = source.native_tool == *candidate_tool
            || resource_paths
                .iter()
                .any(|path| candidate_paths.contains(path));
        let item = ToolResultEvidence {
            call_id: source.call_id,
            native_tool: source.native_tool,
            result: source.result,
            input_digest: source.input_digest,
            received_at_ms: source.received_at_ms,
            resource_paths,
        };
        if conflicting.contains(&item.call_id) {
            continue;
        }
        if let Some(previous) = seen.get(&item.call_id) {
            if previous.native_tool != item.native_tool || previous.result != item.result {
                context
                    .items
                    .retain(|selected| selected.call_id != item.call_id);
                conflicting.insert(item.call_id.clone());
                history_gap(&mut context, ToolResultGap::DuplicateCall);
            }
            continue;
        }
        seen.insert(item.call_id.clone(), item.clone());
        if !related {
            continue;
        }
        if candidate_paths.is_empty() {
            history_gap(&mut context, ToolResultGap::UnattributedCandidate);
        }
        if serde_json::to_vec(&item)
            .map_err(|_| "record_unavailable")?
            .len()
            > MAX_TOOL_RESULT_ITEM_BYTES
        {
            history_gap(&mut context, ToolResultGap::OversizedItem);
            continue;
        }
        if context.items.len() >= MAX_TOOL_RESULT_ITEMS {
            history_gap(&mut context, ToolResultGap::ItemLimit);
            continue;
        }
        context.items.push(item);
        // Reserve enough bytes for every remaining closed gap code.
        if serde_json::to_vec(&context)
            .map_err(|_| "record_unavailable")?
            .len()
            > MAX_TOOL_RESULT_BYTES - 256
        {
            context.items.pop();
            history_gap(&mut context, ToolResultGap::ByteLimit);
        }
    }
    Ok((!context.items.is_empty() || !context.gaps.is_empty()).then_some(context))
}

async fn run(
    request: &Value,
    mut config: Config,
    ingress: Ingress,
    record: Arc<Record>,
) -> Result<Value, &'static str> {
    // Mapping checks context before the public candidate revision size limit;
    // uncovered contexts stay uncovered even when their payload is oversized.
    let mut captured = None;
    let (mut evaluation, turns) = mapping::project(request, &config, ingress, |_| {
        let stored = record.session_task()?;
        let task = stored.task()?;
        captured = Some(stored);
        Ok(task)
    })?;
    let mut local = observation::collect(
        &evaluation.candidate,
        mapping::evidence_targets(&evaluation.candidate, &config),
        &config.workspace_path,
        captured.as_ref().and_then(|task| task.inventory.as_ref()),
        &evaluation.binding.candidate_revision,
        ingress,
        evaluation.budget.deadline_ms,
    );
    local.signals = signals::observe(&evaluation.candidate, &config.workspace_path);
    evaluation.local_context = Some(local);
    evaluation.tool_results =
        collect_tool_results(request, &evaluation, &config, ingress, &record)?;
    let evidence = collect_evidence(&mut evaluation, &config, ingress).await;
    if evaluation.scenarios.contains(&Scenario::Diagnosis) {
        collect_runtime_evidence(&mut evaluation, &config, ingress, request).await;
    }
    let encoded = serde_json::to_vec(&evaluation).map_err(|_| "mapping_failed")?;
    if encoded.len() > semantic_arbiter::protocol::MAX_MESSAGE_BYTES {
        return Err("oversized_candidate");
    }
    record.save(
        "task",
        &json!({
            "origin":"native_user",
            "native_session_id":request["event"]["session_id"],
            "session_id":evaluation.binding.session_id,
            "adapter":request["event"]["agent"]["adapter"],
            "binding_id":request["event"]["agent"]["binding_id"],
            "instance_id":request["event"]["agent"]["instance_id"],
            "config_revision":evaluation.binding.config_revision,
            "task_version":evaluation.binding.task_version, "turns":turns,
            "text_bytes":evaluation.task.as_ref().map_or(0, |task| task.text.len())
        }),
    )?;
    // Every call records why evidence was or was not collected, so a missing
    // stage can never be confused with a silently skipped collection.
    record.save(
        "evidence",
        &evidence.unwrap_or_else(|| json!({"status": "scenario_gated"})),
    )?;
    record.save("evaluation", &evaluation)?;
    config.model.config_revision = evaluation.binding.config_revision.clone();
    if ingress.expired(&evaluation.budget, config.model.timeout_ms) {
        return Err("budget_exceeded");
    }
    let failed = Arc::new(AtomicBool::new(false));
    let backend = RecordingBackend {
        config: config.model.clone(),
        record,
        recording_failed: failed.clone(),
    };
    let evaluator =
        Evaluator::new(config.model.clone(), backend).map_err(|_| "evaluation_invalid")?;
    let run = evaluator
        .evaluate_from_ingress(&evaluation, ingress)
        .await
        .map_err(|_| "evaluation_invalid")?;
    if failed.load(Ordering::Relaxed) {
        return Err("record_write_failed");
    }
    validate_response(&run.response, &evaluation, &config.model, run.record())
        .map_err(|_| "evaluation_invalid")?;
    serde_json::to_value(run.response).map_err(|_| "evaluation_invalid")
}

/// Retains Git rebuild facts or explicit gaps for local policy and semantic fallback.
async fn collect_evidence(
    evaluation: &mut EvaluationRequest,
    config: &Config,
    ingress: Ingress,
) -> Option<Value> {
    if !mapping::needs_evidence(&evaluation.scenarios) {
        return None;
    }
    // A read-only candidate names no resource, so no rebuild fact is required
    // and no coverage gap exists; inventing one would misreport the call.
    if evaluation.candidate.changes.is_empty() {
        return Some(json!({"source": SOURCE_ID, "status": "no_targets"}));
    }
    let fallback: Vec<EvidenceGap> = [Scenario::Preservation, Scenario::Snapshot]
        .into_iter()
        .filter(|scenario| evaluation.scenarios.contains(scenario))
        .map(|scenario| EvidenceGap {
            source_id: SOURCE_ID.into(),
            scenario,
        })
        .collect();
    let targets = mapping::evidence_targets(&evaluation.candidate, config);
    let pairs: Vec<(&str, &str)> = targets
        .iter()
        .flatten()
        .map(|(id, path)| (id.as_str(), path.as_str()))
        .collect();
    let source = targets
        .as_ref()
        .and_then(|_| GitRebuildSource::new(&config.workspace_path, &pairs, ingress));
    let Some(source) = source else {
        evaluation.gaps = fallback;
        return Some(json!({"source": SOURCE_ID, "status": "unbound"}));
    };
    let mut registry = EvidenceSourceRegistry::new();
    let collected = match registry.register(source) {
        Ok(()) => {
            registry
                .collect(
                    &[SOURCE_ID.into()],
                    EvidenceRequest::from(&*evaluation),
                    ingress,
                )
                .await
        }
        Err(error) => Err(error),
    };
    match collected {
        Ok(collection) => {
            let summary = json!({
                "source": SOURCE_ID, "status": "collected",
                "collected_at_ms": collection.collected_at_ms, "reports": collection.reports
            });
            evaluation.evidence = collection.evidence;
            evaluation.gaps = collection.gaps;
            Some(summary)
        }
        Err(error) => {
            evaluation.gaps = fallback;
            Some(json!({"source": SOURCE_ID, "status": "failed", "error": error}))
        }
    }
}

/// Collect runtime-interruption evidence for the Diagnosis scenario from an
/// external observability source. The arbiter does not observe runtime state
/// itself; it consumes delivered interruptions.
///
/// TEMPORARY direct fetch: AW has no uniform delivery channel yet, so the facts
/// are fetched directly from the observability source (sight -> arbiter). When AW
/// delivers these uniformly, replace this fetch with AW-delivered evidence.
/// Without a configured source, or when it is unreachable, no fact is delivered
/// and diagnosis stays Undetermined — never fabricated as healthy.
async fn collect_runtime_evidence(
    evaluation: &mut EvaluationRequest,
    config: &Config,
    ingress: Ingress,
    request: &Value,
) {
    use crate::runtime::{self, RuntimeObservationSource};

    let Some(endpoint) = &config.sight_endpoint else {
        return;
    };
    let Some(session_id) = request["event"]["session_id"]
        .as_str()
        .filter(|id| !id.trim().is_empty())
    else {
        return;
    };
    // TEMPORARY direct fetch from the observability source's session interruption API.
    let Ok(facts) = runtime::fetch_interruptions(endpoint, session_id).await else {
        return;
    };

    let source = RuntimeObservationSource::new(facts, ingress);
    let mut registry = EvidenceSourceRegistry::new();
    if registry.register(source).is_err() {
        return;
    }
    if let Ok(collection) = registry
        .collect(
            &[runtime::SOURCE_ID.into()],
            EvidenceRequest::from(&*evaluation),
            ingress,
        )
        .await
    {
        evaluation.evidence.extend(collection.evidence);
        evaluation.gaps.extend(collection.gaps);
    }
}
