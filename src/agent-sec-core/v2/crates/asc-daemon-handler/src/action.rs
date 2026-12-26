//! Code-scan protocol projection over the daemon Action application service.

use asc_action_runtime::ExecutionControl;
use asc_action_types::CodeScanRequest;
use asc_daemon_core::{ActionService, PeerCredentials};
use asc_daemon_protocol::{
    CodeScanParams, DaemonResponse, MAX_DAEMON_ERROR_MESSAGE_BYTES, RequestId, error_code,
};
use asc_daemon_service::DispatchControl;
use std::sync::Arc;

const INVALID_PARAMETER_MESSAGE: &str = "request parameters are invalid";

/// Code-scan protocol adapter backed by the shared action runtime.
pub(super) struct CodeScanHandler {
    application: Arc<ActionService>,
}

impl CodeScanHandler {
    pub(super) fn new(application: Arc<ActionService>) -> Self {
        Self { application }
    }

    /// Runs one scan and projects its result or a parameter failure.
    ///
    /// A scan that produces an error verdict is still a successful request: the
    /// scan ran and returned a verdict the caller must act on. Only malformed
    /// parameters, an unsupported language name, or an unsupported engine mode
    /// become protocol errors.
    pub(super) fn handle(
        &self,
        request_id: RequestId,
        peer: PeerCredentials,
        control: &DispatchControl,
        params: serde_json::Value,
    ) -> DaemonResponse {
        let params: CodeScanParams = match serde_json::from_value(params) {
            Ok(params) => params,
            Err(error) => {
                return DaemonResponse::error(
                    request_id,
                    error_code::INVALID_REQUEST,
                    &bounded_parameter_error(&error),
                );
            }
        };

        let request = CodeScanRequest {
            code: params.code,
            language: params.language,
            rules: params.rules,
            mode: params.mode,
        };
        let Ok(outcome) = self.application.code_scan(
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
        Self::project_outcome(request_id, outcome)
    }

    fn project_outcome(
        request_id: RequestId,
        outcome: asc_action_types::ActionOutcome,
    ) -> DaemonResponse {
        if matches!(
            outcome.error_type.as_str(),
            "scan_cancelled" | "scan_deadline_exceeded"
        ) {
            return DaemonResponse::error(
                request_id,
                error_code::DEADLINE_EXCEEDED,
                outcome.error.as_deref().unwrap_or("scan interrupted"),
            );
        }
        if matches!(
            outcome.error_type.as_str(),
            "ErrUnsupportedLang" | "ErrInvalidMode"
        ) {
            let message = outcome
                .error
                .as_deref()
                .and_then(|error| error.strip_prefix("scan error: "))
                .unwrap_or(INVALID_PARAMETER_MESSAGE);
            return DaemonResponse::error(request_id, error_code::INVALID_ARGUMENT, message);
        }
        match project_value(serde_json::Value::Object(outcome.data)) {
            Ok(value) => DaemonResponse::success(request_id, value),
            // A ScanResult is a fixed, bounded shape of owned strings; failing
            // to serialize it would be an internal invariant break, not caller
            // input, so it is projected as an internal error.
            Err(()) => DaemonResponse::error(
                request_id,
                error_code::INTERNAL,
                "scan result is unprojectable",
            ),
        }
    }
}

/// Validates the capability's owned JSON object for transport projection.
fn project_value(value: serde_json::Value) -> Result<serde_json::Value, ()> {
    if value.is_object() {
        Ok(value)
    } else {
        Err(())
    }
}

fn bounded_parameter_error(error: &serde_json::Error) -> String {
    let message = error.to_string();
    if message.len() > MAX_DAEMON_ERROR_MESSAGE_BYTES {
        INVALID_PARAMETER_MESSAGE.to_owned()
    } else {
        message
    }
}

#[cfg(test)]
mod tests {
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    use asc_action_runtime::{
        ActionRuntime, CapabilityExecutor, SecurityEventSink,
        testing::{audit_finalizer, discarding_finalizer},
    };
    use asc_action_types::ActionId;
    use asc_capability_code_scan::{CodeScanAuditProjector, CodeScanExecutor};
    use asc_capability_prompt_scan::{
        CachingScannerProvider, PromptScanAuditProjector, PromptScanExecutor, PromptScanWarmup,
    };
    use asc_security_events::SecurityEvent;

    use super::*;

    struct NoopSink;

    impl SecurityEventSink for NoopSink {
        fn write(&self, _: &SecurityEvent) {}
    }

    #[derive(Default)]
    struct RecordingSink(std::sync::Mutex<Vec<SecurityEvent>>);

    impl SecurityEventSink for RecordingSink {
        fn write(&self, event: &SecurityEvent) {
            self.0.lock().expect("sink lock").push(event.clone());
        }
    }

    fn with_sink(sink: Arc<dyn SecurityEventSink>) -> CodeScanHandler {
        CodeScanHandler::new(action_service_with_code_executor(
            sink,
            CodeScanExecutor::default(),
        ))
    }

    /// Builds an `ActionService` with a custom code-scan executor; the prompt
    /// runtime stays the real one because these tests never invoke it.
    fn action_service_with_code_executor<E>(
        sink: Arc<dyn SecurityEventSink>,
        code_executor: E,
    ) -> Arc<ActionService>
    where
        E: CapabilityExecutor<Request = CodeScanRequest> + 'static,
    {
        Arc::new(ActionService::new(
            ActionRuntime::new(
                ActionId::CodeScan,
                code_executor,
                CodeScanAuditProjector,
                audit_finalizer(sink.clone()),
            ),
            ActionRuntime::new(
                ActionId::PiiScan,
                asc_capability_pii_scan::PiiScanExecutor::new(Arc::new(
                    asc_capability_pii_scan::PiiRuleSet::builtin().unwrap(),
                )),
                asc_capability_pii_scan::PiiAuditProjector,
                discarding_finalizer(),
            ),
            ActionRuntime::new(
                ActionId::PromptScan,
                PromptScanExecutor::default(),
                PromptScanAuditProjector,
                audit_finalizer(sink),
            ),
            PromptScanWarmup::new(Arc::new(CachingScannerProvider::default())),
        ))
    }

    fn handler() -> CodeScanHandler {
        with_sink(Arc::new(NoopSink))
    }

    fn response(params: serde_json::Value) -> DaemonResponse {
        let control = DispatchControl::new(Instant::now() + Duration::from_secs(30));
        handler().handle(
            RequestId::new("test").expect("non-empty request id"),
            PeerCredentials::new(1000, 1000, 1000),
            &control,
            params,
        )
    }

    fn success_value(response: DaemonResponse) -> serde_json::Value {
        match response {
            DaemonResponse::Success(response) => response.result,
            DaemonResponse::Error(response) => {
                panic!("expected success, got error {}", response.error.message())
            }
        }
    }

    fn error_code_of(response: DaemonResponse) -> String {
        match response {
            DaemonResponse::Error(response) => response.error.code.as_str().to_owned(),
            DaemonResponse::Success(_) => panic!("expected an error response"),
        }
    }

    #[test]
    fn interrupted_scans_return_deadline_exceeded() {
        for (kind, message) in [
            ("scan_cancelled", "scan cancelled"),
            ("scan_deadline_exceeded", "scan deadline exceeded"),
        ] {
            let outcome = asc_action_types::ActionOutcome {
                success: false,
                exit_code: 1,
                error_type: kind.to_owned(),
                error: Some(message.to_owned()),
                data: serde_json::Map::new(),
            };
            let DaemonResponse::Error(response) =
                CodeScanHandler::project_outcome(RequestId::new("test").unwrap(), outcome)
            else {
                panic!("expected an error response")
            };
            assert_eq!(response.error.code.as_str(), error_code::DEADLINE_EXCEEDED);
            assert_eq!(response.error.message(), message);
        }
    }

    #[test]
    fn clean_code_scans_to_a_pass_verdict() {
        let value = success_value(response(
            serde_json::json!({"code": "echo hi", "language": "bash"}),
        ));
        assert_eq!(value["ok"], serde_json::json!(true));
        assert_eq!(value["verdict"], serde_json::json!("pass"));
    }

    #[test]
    fn dangerous_code_reports_findings() {
        let value = success_value(response(
            serde_json::json!({"code": "rm -rf /tmp/x", "language": "bash"}),
        ));
        assert_eq!(value["verdict"], serde_json::json!("warn"));
    }

    #[test]
    fn an_error_verdict_is_still_a_success_response() {
        let value = success_value(response(
            serde_json::json!({"code": "   ", "language": "python"}),
        ));
        assert_eq!(value["verdict"], serde_json::json!("error"));
    }

    #[test]
    fn an_unsupported_language_is_invalid_argument() {
        assert_eq!(
            error_code_of(response(
                serde_json::json!({"code": "puts 1", "language": "ruby"})
            )),
            error_code::INVALID_ARGUMENT
        );
    }

    #[test]
    fn an_unsupported_mode_is_invalid_argument() {
        for mode in ["bogus", ""] {
            let response =
                response(serde_json::json!({"code": "rm -rf /", "language": "bash", "mode": mode}));
            assert_eq!(error_code_of(response), error_code::INVALID_ARGUMENT);
            let response = self::response(
                serde_json::json!({"code": "rm -rf /", "language": "bash", "mode": mode}),
            );
            let DaemonResponse::Error(error) = response else {
                panic!("expected an error response");
            };
            assert_eq!(
                error.error.message(),
                format!("invalid mode '{mode}'. Choose from: regex, llm")
            );
        }
    }

    #[test]
    fn omitted_language_scans_code_as_bash() {
        let value = success_value(response(serde_json::json!({"code": "rm -rf /"})));
        assert_eq!(value["ok"], serde_json::json!(true));
        assert_eq!(value["verdict"], serde_json::json!("warn"));
        assert_eq!(value["language"], serde_json::json!("bash"));
        assert!(
            value["findings"].as_array().is_some_and(|findings| findings
                .iter()
                .any(|finding| finding["rule_id"] == "shell-recursive-delete")),
            "expected recursive-delete finding: {value}"
        );
    }

    #[test]
    fn omitted_code_yields_an_error_verdict() {
        let value = success_value(response(serde_json::json!({})));
        assert_eq!(value["ok"], serde_json::json!(false));
        assert_eq!(value["verdict"], serde_json::json!("error"));
        assert_eq!(value["language"], serde_json::json!("bash"));
        assert_eq!(
            value["summary"],
            serde_json::json!("scan error: empty input code")
        );
    }

    #[test]
    fn malformed_parameters_are_invalid_request() {
        for params in [
            serde_json::json!({"code": 42, "language": "bash"}),
            serde_json::json!({"code": "echo hi", "language": "bash", "extra": true}),
        ] {
            assert_eq!(error_code_of(response(params)), error_code::INVALID_REQUEST);
        }
    }

    #[test]
    fn event_uses_kernel_peer_identity_not_daemon_identity() {
        let sink = Arc::new(RecordingSink::default());
        let handler = with_sink(sink.clone());
        let control = DispatchControl::new(Instant::now() + Duration::from_secs(30));
        let response = handler.handle(
            RequestId::new("test").expect("non-empty request id"),
            PeerCredentials::new(1001, 1002, 1003),
            &control,
            serde_json::json!({"code": "echo hi", "language": "bash"}),
        );

        let _ = success_value(response);
        let events = sink.0.lock().expect("sink lock");
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].uid, 1001);
        assert_eq!(events[0].pid, 1003);
        assert_eq!(events[0].details["request"]["code"], "echo hi");
    }

    struct PanickingExecutor;
    impl asc_action_runtime::CapabilityExecutor for PanickingExecutor {
        type Request = CodeScanRequest;
        fn execute(
            &self,
            _: &ExecutionControl,
            _: &CodeScanRequest,
        ) -> asc_action_types::ActionOutcome {
            panic!("SECRET_EXECUTOR_PAYLOAD")
        }
    }

    #[test]
    fn unexpected_execution_failure_is_a_safe_core_error_after_finalization() {
        let sink = Arc::new(RecordingSink::default());
        let handler = CodeScanHandler::new(action_service_with_code_executor(
            sink.clone(),
            PanickingExecutor,
        ));
        let response = handler.handle(
            RequestId::new("test").unwrap(),
            PeerCredentials::new(1001, 1002, 1003),
            &DispatchControl::new(Instant::now() + Duration::from_secs(30)),
            serde_json::json!({"code":"SECRET_REQUEST", "language":"bash"}),
        );
        let value = serde_json::to_value(&response).unwrap();
        assert_eq!(value["error"]["code"], error_code::INTERNAL);
        assert_eq!(value["error"]["message"], "capability execution failed");
        assert!(!value.to_string().contains("SECRET"));
        let events = sink.0.lock().unwrap();
        assert_eq!(events.len(), 1);
        assert_eq!(events[0].details["error_type"], "InternalExecutionError");
        assert!(
            !serde_json::to_string(&events[0])
                .unwrap()
                .contains("SECRET")
        );
    }

    #[test]
    fn llm_mode_yields_an_engine_unavailable_verdict_not_a_protocol_error() {
        let value = success_value(response(
            serde_json::json!({"code": "echo hi", "language": "bash", "mode": "llm"}),
        ));
        assert_eq!(
            value["summary"],
            serde_json::json!("scan error: model 'warden' not available")
        );
    }
}
