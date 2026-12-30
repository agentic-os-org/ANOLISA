//! Audit projection for prompt scans.

use asc_action_runtime::AuditProjector;
use asc_action_types::{ActionOutcome, AuditProjection, Failure, PromptScanRequest};
use serde_json::{Map, Value, json};
use sha2::{Digest, Sha256};

// The CLI summary quotes the first match. Model reasons and failure messages
// can also echo input, so build the event from structured fields only.
fn audit_result(data: &Map<String, Value>) -> Map<String, Value> {
    let mut result: Map<_, _> = [
        "schema_version",
        "ok",
        "verdict",
        "risk_level",
        "threat_type",
        "confidence",
        "engine_version",
        "elapsed_ms",
        "engine_init_ms",
        "scan_ms",
        "input_truncated",
        "input_bytes_scanned",
        "degraded",
        "layer_results",
    ]
    .into_iter()
    .filter_map(|key| data.get(key).map(|value| (key.to_owned(), value.clone())))
    .collect();
    if let Some(Value::Array(findings)) = data.get("findings") {
        let findings: Vec<_> = findings
            .iter()
            .filter_map(|finding| finding.get("rule_id")?.as_str())
            .map(|id| json!({"rule_id": id}))
            .collect();
        let verdict = data
            .get("verdict")
            .and_then(Value::as_str)
            .unwrap_or("unknown");
        result.insert(
            "summary".into(),
            json!(format!(
                "Prompt scan {verdict} ({} findings)",
                findings.len()
            )),
        );
        result.insert("findings".into(), Value::Array(findings));
    }
    result
}

/// Projects prompt-scan inputs and outputs into `SecurityEvent.details`.
#[derive(Debug, Default, Clone, Copy)]
pub struct PromptScanAuditProjector;

impl AuditProjector for PromptScanAuditProjector {
    type Request = PromptScanRequest;

    fn project(&self, request: &PromptScanRequest, outcome: &ActionOutcome) -> AuditProjection {
        let mut audited_request = Map::new();
        audited_request.insert(
            "text_sha256".into(),
            json!(format!("{:x}", Sha256::digest(request.text.as_bytes()))),
        );
        if let Some(mode) = &request.mode {
            audited_request.insert("mode".to_owned(), Value::String(mode.clone()));
        }
        if let Some(source) = &request.source {
            audited_request.insert("source".to_owned(), Value::String(source.clone()));
        }
        if let Some(model) = &request.model {
            audited_request.insert("model".to_owned(), Value::String(model.clone()));
        }
        AuditProjection::Completed {
            request: audited_request,
            result: audit_result(&outcome.data),
            failure: (!outcome.success && !outcome.error_type.is_empty()).then(|| Failure {
                error: Some("Prompt scan failed".to_owned()),
                error_type: outcome.error_type.clone(),
                exit_code: outcome.exit_code,
            }),
        }
    }
}

#[cfg(test)]
mod tests {
    use asc_action_runtime::AuditProjector;
    use serde_json::json;

    use super::*;

    #[test]
    fn preserves_request_and_result_shapes() {
        let outcome = ActionOutcome {
            success: true,
            exit_code: 0,
            error: None,
            error_type: String::new(),
            data: Map::from_iter([(String::from("verdict"), json!("pass"))]),
        };
        let projection = PromptScanAuditProjector.project(
            &PromptScanRequest {
                text: "hello".to_owned(),
                mode: Some("fast".to_owned()),
                source: Some("user_input".to_owned()),
                model: None,
                model_service_base_url: Some("http://127.0.0.1:18434".to_owned()),
                assistant_response: None,
                history: None,
            },
            &outcome,
        );
        assert_eq!(
            projection.into_details(),
            json!({
                "request": {
                    "text_sha256": "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824",
                    "mode": "fast", "source": "user_input"
                },
                "result": {"verdict": "pass"}
            })
            .as_object()
            .expect("object")
            .clone()
        );
    }

    #[test]
    fn optional_request_fields_are_omitted_when_absent() {
        let outcome = ActionOutcome {
            success: true,
            exit_code: 0,
            error: None,
            error_type: String::new(),
            data: Map::new(),
        };
        let projection = PromptScanAuditProjector.project(
            &PromptScanRequest {
                text: "hello".to_owned(),
                mode: None,
                source: None,
                model: None,
                model_service_base_url: None,
                assistant_response: None,
                history: None,
            },
            &outcome,
        );
        let details = projection.into_details();
        let request = details
            .get("request")
            .and_then(Value::as_object)
            .expect("request");
        assert_eq!(request.len(), 1);
        assert!(request.contains_key("text_sha256"));
    }

    #[test]
    fn failed_outcomes_append_failure_fields() {
        let outcome = ActionOutcome {
            success: false,
            exit_code: 1,
            error: Some("unsupported prompt scan mode: \"turbo\"".to_owned()),
            error_type: "ErrInvalidMode".to_owned(),
            data: Map::new(),
        };
        let details = PromptScanAuditProjector
            .project(
                &PromptScanRequest {
                    text: "hello".to_owned(),
                    mode: Some("turbo".to_owned()),
                    source: None,
                    model: Some("modelscope.cn/ANOLISA/Warden-Gen-0.6B-GGUF".to_owned()),
                    model_service_base_url: None,
                    assistant_response: None,
                    history: None,
                },
                &outcome,
            )
            .into_details();
        assert_eq!(details["error"], "Prompt scan failed");
        assert!(!details["request"].as_object().unwrap().contains_key("text"));
        assert_eq!(details["error_type"], json!("ErrInvalidMode"));
        assert_eq!(details["exit_code"], json!(1));
        // The backend override reaches the audit trail even for a request the
        // scanner never ran, so post-incident review can see what was chosen.
        assert_eq!(
            details["request"]["model"],
            json!("modelscope.cn/ANOLISA/Warden-Gen-0.6B-GGUF")
        );
    }
}
