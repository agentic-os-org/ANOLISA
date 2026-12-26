//! Authorized PII method adapter; request failures share action finalization.

use std::sync::Arc;

use asc_action_runtime::ExecutionControl;
use asc_action_types::{PiiScanOptions, PiiScanRequest, Source};
use asc_daemon_core::{ActionService, PeerCredentials};
use asc_daemon_protocol::{DaemonResponse, PiiScanParams, RequestId, error_code};
use asc_daemon_service::DispatchControl;
use serde_json::Value;

pub(super) struct PiiScanHandler {
    application: Arc<ActionService>,
}

impl PiiScanHandler {
    pub(super) fn new(application: Arc<ActionService>) -> Self {
        Self { application }
    }

    pub(super) fn handle(
        &self,
        request_id: RequestId,
        peer: PeerCredentials,
        control: &DispatchControl,
        params: Value,
    ) -> DaemonResponse {
        let Ok(params) = serde_json::from_value::<PiiScanParams>(params) else {
            return self.reject(request_id, peer, error_code::INVALID_REQUEST);
        };
        let source = serde_json::from_value::<Source>(Value::String(params.source.clone()))
            .unwrap_or_default();
        if !valid_limits(&params) {
            return self.reject(request_id, peer, error_code::INVALID_ARGUMENT);
        }
        let request = PiiScanRequest {
            text: params.text,
            options: PiiScanOptions {
                source,
                include_low_confidence: params.include_low_confidence,
                raw_evidence: params.raw_evidence,
                redact_output: params.redact_output,
                max_bytes: params.max_bytes,
                input_truncated: params.input_truncated,
                input_bytes_scanned: params.input_bytes_scanned,
            },
            agent_name: asc_observability::snapshot().agent.remove("agent_name"),
        };
        let Ok(outcome) = self.application.pii_scan(
            peer,
            &ExecutionControl {
                deadline: control.deadline(),
                cancelled: control.is_cancelled(),
            },
            &request,
        ) else {
            return DaemonResponse::error(
                request_id,
                error_code::INTERNAL,
                "capability execution failed",
            );
        };
        DaemonResponse::success(request_id, Value::Object(outcome.data))
    }

    fn reject(&self, request_id: RequestId, peer: PeerCredentials, code: &str) -> DaemonResponse {
        self.application.reject_pii_scan(peer);
        DaemonResponse::error(request_id, code, "PII scan parameters are invalid")
    }
}

fn valid_limits(params: &PiiScanParams) -> bool {
    params.max_bytes != Some(0)
        && params.input_bytes_scanned.is_none_or(|count| {
            count >= params.text.len()
                && count
                    <= params
                        .text
                        .len()
                        .saturating_add(if params.input_truncated { 3 } else { 0 })
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    use asc_action_runtime::{
        ActionRuntime, CapabilityExecutor, SecurityEventSink,
        testing::{audit_finalizer, discarding_finalizer},
    };
    use asc_action_types::{ActionId, ActionOutcome};
    use asc_capability_code_scan::{CodeScanAuditProjector, CodeScanExecutor};
    use asc_capability_pii_scan::{PiiAuditProjector, PiiRuleSet, PiiScanExecutor};
    use asc_capability_prompt_scan::{
        CachingScannerProvider, PromptScanAuditProjector, PromptScanExecutor, PromptScanWarmup,
    };
    use asc_security_events::SecurityEvent;
    use std::sync::Mutex;
    use std::time::{Duration, Instant};

    #[derive(Default)]
    struct Sink(Mutex<Vec<SecurityEvent>>);
    impl SecurityEventSink for Sink {
        fn write(&self, event: &SecurityEvent) {
            self.0.lock().unwrap().push(event.clone());
        }
    }
    struct PanickingExecutor;
    impl CapabilityExecutor for PanickingExecutor {
        type Request = PiiScanRequest;
        fn execute(&self, _: &ExecutionControl, _: &PiiScanRequest) -> ActionOutcome {
            panic!("PRIVATE_EXECUTOR_PAYLOAD")
        }
    }

    #[test]
    fn null_text_and_unknown_source_normalize_to_documented_defaults() {
        let handler = builtin_pii_handler();
        let normalized = scan(
            &handler,
            serde_json::json!({"text": null, "source": "PRIVATE_SOURCE"}),
        );
        assert_eq!(normalized["result"]["ok"], true, "{normalized}");
        assert_eq!(normalized["result"]["verdict"], "pass", "{normalized}");
        assert_eq!(normalized["result"]["summary"]["source"], "unknown");
        assert_eq!(normalized["result"]["summary"]["bytes_scanned"], 0);
        assert_eq!(normalized["result"]["findings"], serde_json::json!([]));
        assert!(!normalized.to_string().contains("PRIVATE"));

        let unknown = scan(
            &handler,
            serde_json::json!({"text": "hello", "source": "USER_INPUT"}),
        );
        assert_eq!(unknown["result"]["verdict"], "pass", "{unknown}");
        assert_eq!(unknown["result"]["summary"]["source"], "unknown");
        assert!(!unknown.to_string().contains("USER_INPUT"));

        let known = scan(
            &handler,
            serde_json::json!({"text": "hello", "source": "manual"}),
        );
        assert_eq!(known["result"]["verdict"], "pass", "{known}");
        assert_eq!(known["result"]["summary"]["source"], "manual");
    }

    #[test]
    fn protocol_type_errors_and_invalid_limits_still_reject() {
        let handler = builtin_pii_handler();
        for params in [
            serde_json::json!({}),
            serde_json::json!({"text": 3}),
            serde_json::json!({"text": "hello", "source": 7}),
        ] {
            let response = scan(&handler, params);
            assert_eq!(
                response["error"]["code"],
                error_code::INVALID_REQUEST,
                "{response}"
            );
        }
        let response = scan(
            &handler,
            serde_json::json!({"text": "hello", "maxBytes": 0}),
        );
        assert_eq!(
            response["error"]["code"],
            error_code::INVALID_ARGUMENT,
            "{response}"
        );
    }

    fn builtin_pii_handler() -> PiiScanHandler {
        PiiScanHandler::new(Arc::new(ActionService::new(
            ActionRuntime::new(
                ActionId::CodeScan,
                CodeScanExecutor::default(),
                CodeScanAuditProjector,
                discarding_finalizer(),
            ),
            ActionRuntime::new(
                ActionId::PiiScan,
                PiiScanExecutor::new(Arc::new(PiiRuleSet::builtin().unwrap())),
                PiiAuditProjector,
                discarding_finalizer(),
            ),
            ActionRuntime::new(
                ActionId::PromptScan,
                PromptScanExecutor::default(),
                PromptScanAuditProjector,
                discarding_finalizer(),
            ),
            PromptScanWarmup::new(Arc::new(CachingScannerProvider::default())),
        )))
    }

    fn scan(handler: &PiiScanHandler, params: serde_json::Value) -> serde_json::Value {
        let response = handler.handle(
            RequestId::new("test").unwrap(),
            PeerCredentials::new(1001, 1002, 1003),
            &DispatchControl::new(Instant::now() + Duration::from_secs(5)),
            params,
        );
        serde_json::to_value(response).unwrap()
    }

    #[test]
    fn unexpected_execution_failure_is_finalized_before_safe_protocol_error() {
        let sink = Arc::new(Sink::default());
        let handler = PiiScanHandler::new(Arc::new(ActionService::new(
            ActionRuntime::new(
                ActionId::CodeScan,
                CodeScanExecutor::default(),
                CodeScanAuditProjector,
                discarding_finalizer(),
            ),
            ActionRuntime::new(
                ActionId::PiiScan,
                PanickingExecutor,
                PiiAuditProjector,
                audit_finalizer(sink.clone()),
            ),
            ActionRuntime::new(
                ActionId::PromptScan,
                PromptScanExecutor::default(),
                PromptScanAuditProjector,
                discarding_finalizer(),
            ),
            PromptScanWarmup::new(Arc::new(CachingScannerProvider::default())),
        )));
        let context = asc_observability::bind_trace_context_input(
            &asc_observability::Context::new(),
            &serde_json::json!({"traceId":"opaque", "agentName":"codex"}),
        )
        .unwrap();
        let _guard = context.attach();
        let response = handler.handle(
            RequestId::new("test").unwrap(),
            PeerCredentials::new(1001, 1002, 1003),
            &DispatchControl::new(Instant::now() + Duration::from_secs(1)),
            serde_json::json!({"text":"PRIVATE_REQUEST"}),
        );
        let value = serde_json::to_value(response).unwrap();
        assert_eq!(value["error"]["code"], error_code::INTERNAL);
        assert_eq!(value["error"]["message"], "capability execution failed");
        assert!(!value.to_string().contains("PRIVATE"));
        let records = sink.0.lock().unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].uid, 1001);
        assert_eq!(records[0].pid, 1003);
        assert_eq!(records[0].trace_id, "opaque");
        assert_eq!(records[0].details["error_type"], "InternalExecutionError");
        assert!(
            !serde_json::to_string(&records[0])
                .unwrap()
                .contains("PRIVATE")
        );
    }
}
