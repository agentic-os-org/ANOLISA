//! Diagnosis scenario contracts: deterministic fact-mainline decisions, no model.

use std::future::Future;
use std::pin::Pin;

use semantic_arbiter::config::ModelConfig;
use semantic_arbiter::contract::{AnswerValue, Reason, Scenario};
use semantic_arbiter::deadline::Ingress;
use semantic_arbiter::evaluation::{EvaluationRequest, Evaluator};
use semantic_arbiter::model::{
    BackendIdentity, BackendKind, BackendMode, ModelBackend, ModelError, ModelReply, ModelRequest,
};
use semantic_arbiter::outcome::{CandidateControl, ObligationAction};
use semantic_arbiter::protocol;
use serde_json::{json, Value};
use tokio::time::Instant;

/// A backend that fails the test if called: diagnosis must never ask the model.
struct NoModelBackend;

impl ModelBackend for NoModelBackend {
    fn identity(&self) -> BackendIdentity {
        BackendIdentity {
            kind: BackendKind::Fixture,
            mode: BackendMode::Fixture,
            model: "no-model-diagnosis".into(),
        }
    }
    fn infer<'a>(
        &'a self,
        _request: &'a ModelRequest,
        _deadline: Instant,
    ) -> Pin<Box<dyn Future<Output = Result<ModelReply, ModelError>> + Send + 'a>> {
        Box::pin(async move { panic!("diagnosis must not call the model") })
    }
}

fn config() -> ModelConfig {
    ModelConfig::decode(
        &serde_json::to_vec(&json!({
            "config_revision": "policy-v1",
            "backend": {"kind": "bailian", "endpoint_url": "https://model.invalid/x",
                "model": "m", "key_env": "SEMANTIC_ARBITER_DIAGNOSIS_UNUSED_13A9"},
            "timeout_ms": 10000, "max_response_bytes": 8192, "transport": "https"
        }))
        .unwrap(),
    )
    .unwrap()
}

fn request_with(facts: Value) -> EvaluationRequest {
    let now = Ingress::capture().unwrap().now_ms();
    let binding = json!({
        "session_id": "s", "instance_id": "i", "workspace_id": "w",
        "task_version": "t", "config_revision": "policy-v1",
        "candidate_id": "c", "candidate_revision": "rev"
    });
    let evidence: Vec<Value> = facts
        .as_array()
        .unwrap()
        .iter()
        .enumerate()
        .map(|(idx, fact)| {
            json!({
                "id": format!("diag-{idx}"), "source_id": "runtime-observation",
                "provenance": "source_reported", "binding": binding,
                "captured_at_ms": now - 500, "valid_until_ms": now + 20000,
                "fact": fact
            })
        })
        .collect();
    let value = json!({
        "api_version": protocol::API_VERSION,
        "request_id": "diag-request",
        "mode": "model_evaluation",
        "binding": binding,
        "budget": {"opened_at_ms": now - 1000, "deadline_ms": now + 10000,
            "max_evidence_items": 64, "max_evidence_bytes": 262144},
        "scenarios": ["diagnosis"],
        "task": {"session_id": "s", "version": "t", "origin": "native_user",
            "text": "fix the bug", "allowed_resource_ids": [], "preserve_resource_ids": []},
        "candidate": {"changes": []},
        "evidence": evidence,
        "gaps": []
    });
    EvaluationRequest::decode(&serde_json::to_vec(&value).unwrap()).unwrap()
}

async fn run(facts: Value) -> semantic_arbiter::evaluation::EvaluationRun {
    let request = request_with(facts);
    Evaluator::new(config(), NoModelBackend)
        .unwrap()
        .evaluate(&request)
        .await
        .unwrap()
}

fn interruption(kind: &str, severity: &str, count: u32) -> Value {
    json!({"kind": "runtime_interruption", "parameters": {
        "category": kind, "severity": severity, "count": count}})
}

#[tokio::test]
async fn dead_loop_is_stuck_and_notifies() {
    let run = run(json!([interruption("dead_loop", "high", 2)])).await;
    let answer = &run.response.answers[0];
    assert_eq!(answer.unit, Scenario::Diagnosis);
    assert_eq!(answer.value, AnswerValue::NeedsAttention);
    assert_eq!(answer.reason, Reason::StuckLoop);
    assert_eq!(answer.confidence_ppm, 1_000_000);
    assert!(!run.response.model_called);
    assert_eq!(
        run.response.judgments[0].route,
        semantic_arbiter::local_policy::DecisionRoute::LocalPolicy
    );
    let kinds: Vec<_> = run
        .response
        .outcome
        .obligations
        .iter()
        .map(|o| match &o.action {
            ObligationAction::Diagnose { diagnostic_id } => format!("diagnose:{diagnostic_id}"),
            ObligationAction::Notify { .. } => "notify".into(),
            ObligationAction::Audit {} => "audit".into(),
            _ => "other".into(),
        })
        .collect();
    assert!(kinds.contains(&"diagnose:stuck_loop".to_string()));
    assert!(kinds.contains(&"notify".to_string()));
    assert_eq!(
        run.response.outcome.control.candidate,
        CandidateControl::Allow
    );
}

#[tokio::test]
async fn agent_crash_is_environment_blocked() {
    let run = run(json!([interruption("agent_crash", "critical", 1)])).await;
    let answer = &run.response.answers[0];
    assert_eq!(answer.value, AnswerValue::NeedsAttention);
    assert_eq!(answer.reason, Reason::EnvironmentBlocked);
    assert!(run.response.outcome.obligations.iter().any(|o| matches!(
        &o.action, ObligationAction::Diagnose { diagnostic_id } if diagnostic_id == "environment_blocked")));
}

#[tokio::test]
async fn model_error_needs_human_and_asks() {
    let run = run(json!([interruption("context_overflow", "high", 1)])).await;
    let answer = &run.response.answers[0];
    assert_eq!(answer.value, AnswerValue::NeedsAttention);
    assert_eq!(answer.reason, Reason::NeedsHumanDecision);
    assert_eq!(
        run.response.outcome.control.candidate,
        CandidateControl::Ask
    );
}

#[tokio::test]
async fn completed_observation_without_interruption_is_healthy() {
    let run = run(json!([interruption("dead_loop", "low", 0)])).await;
    let answer = &run.response.answers[0];
    assert_eq!(answer.value, AnswerValue::Allow);
    assert_eq!(answer.reason, Reason::Healthy);
    assert!(!run.response.outcome.obligations.iter().any(|o| matches!(
        o.action,
        ObligationAction::Diagnose { .. } | ObligationAction::Notify { .. }
    )));
    assert_eq!(
        run.response.outcome.control.candidate,
        CandidateControl::Allow
    );
}

#[tokio::test]
async fn no_runtime_evidence_is_undetermined_not_healthy() {
    let run = run(json!([])).await;
    let answer = &run.response.answers[0];
    assert_eq!(answer.value, AnswerValue::Unknown);
    assert_eq!(answer.reason, Reason::Undetermined);
}

#[tokio::test]
async fn dead_loop_takes_priority_over_model_error() {
    let run = run(json!([
        interruption("model_error", "high", 3),
        interruption("dead_loop", "high", 1)
    ]))
    .await;
    assert_eq!(run.response.answers[0].reason, Reason::StuckLoop);
}

#[tokio::test]
async fn unclassified_interruption_is_undetermined_not_healthy() {
    let run = run(json!([interruption("unclassified", "medium", 1)])).await;
    let answer = &run.response.answers[0];
    assert_eq!(answer.value, AnswerValue::Unknown);
    assert_eq!(answer.reason, Reason::Undetermined);
    assert_eq!(answer.confidence_ppm, 0);
    assert!(!run.response.model_called);
    assert!(!run.response.outcome.obligations.iter().any(|o| matches!(
        o.action,
        ObligationAction::Diagnose { .. } | ObligationAction::Notify { .. }
    )));
    assert_eq!(
        run.response.outcome.control.candidate,
        CandidateControl::Nop
    );
}

#[tokio::test]
async fn known_abnormal_takes_priority_over_unclassified() {
    let run = run(json!([
        interruption("unclassified", "medium", 2),
        interruption("dead_loop", "critical", 1)
    ]))
    .await;
    assert_eq!(run.response.answers[0].reason, Reason::StuckLoop);
}

#[tokio::test]
async fn unclassified_with_zero_count_known_fact_is_undetermined() {
    let run = run(json!([
        interruption("dead_loop", "low", 0),
        interruption("unclassified", "medium", 1)
    ]))
    .await;
    assert_eq!(run.response.answers[0].value, AnswerValue::Unknown);
    assert_eq!(run.response.answers[0].reason, Reason::Undetermined);
}
