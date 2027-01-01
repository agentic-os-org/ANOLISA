//! Daemon request and response formats, frame limits and allowed methods.

use aw_provider_sec_core::daemon_client::{
    build_request, decode_response, encode_bounded_request, DaemonError, DaemonRequest,
    ErrorResponse, SuccessResponse, COMPATIBILITY_VERSION_V1, TRACE_CARRIER_VERSION_V1,
};
use serde_json::{json, Value};

#[test]
fn daemon_request_wire_contract_forbids_client_request_id_and_requires_v1_carriers() {
    let trace_ctx = json!({
        "agent_name": "qoder",
        "session_id": "sess-1",
        "run_id": "run-1",
        "tool_call_id": "call-1",
        "trace_id": "legacy-trace-1",
        "invocation_label": "hook-1"
    });
    let req = build_request("action.code_scan", json!({"code": "print(1)"}), &trace_ctx)
        .expect("build request");
    let wire: Value = serde_json::to_value(&req).expect("serialize");
    assert!(
        wire.get("requestId").is_none(),
        "DaemonRequest must not include client requestId"
    );
    assert_eq!(wire["method"], "action.code_scan");
    assert_eq!(wire["traceContext"]["version"], TRACE_CARRIER_VERSION_V1);
    assert!(wire["traceContext"]["baggage"]
        .as_str()
        .unwrap()
        .contains("agentsec.agent.name=qoder"));
    assert_eq!(wire["compatibility"]["version"], COMPATIBILITY_VERSION_V1);
    assert_eq!(wire["compatibility"]["traceId"], "legacy-trace-1");

    // Strict deserialization rejects client requestId or any unknown field.
    let with_request_id = json!({
        "requestId": "client-123",
        "method": "action.code_scan",
        "params": {}
    });
    assert!(
        serde_json::from_value::<DaemonRequest>(with_request_id).is_err(),
        "DaemonRequest must reject unknown field requestId"
    );

    // decode_response accepts any non-empty server-generated requestId.
    let ok_bytes = serde_json::to_vec(&SuccessResponse {
        request_id: "daemon-uuid-999".to_owned(),
        result: json!({"ok": true, "verdict": "pass"}),
    })
    .unwrap();
    let decoded = decode_response(&ok_bytes).expect("decode server response");
    assert_eq!(decoded["verdict"], "pass");

    let err_bytes = serde_json::to_vec(&ErrorResponse {
        request_id: "daemon-uuid-err".to_owned(),
        error: DaemonError {
            code: "SCAN_FAILED".to_owned(),
            message: "backend error".to_owned(),
        },
    })
    .unwrap();
    assert_eq!(decode_response(&err_bytes), Err("daemon_failed"));
}

#[test]
fn daemon_client_enforces_independent_business_and_context_frame_budgets() {
    // Envelope overhead (`{"method":"action.code_scan","params":` + `}` + LF) pushes a
    // 4 MiB - 20 byte params object over MAX_BUSINESS_BYTES (4 MiB) even though total
    // length stays well below MAX_REQUEST_FRAME_BYTES (4 MiB + 32 KiB).
    let max_business = 4 * 1024 * 1024;
    let params = json!({"code": "a".repeat(max_business - 20)});
    assert!(serde_json::to_vec(&params).unwrap().len() <= max_business);
    let req = build_request("action.code_scan", params, &json!({})).unwrap();
    assert_eq!(
        encode_bounded_request(&req).unwrap_err(),
        "daemon_frame_limit"
    );

    // Context budget (`traceContext` + `compatibility` <= 32 KiB) is checked together, not individually.
    let max_ctx = 32 * 1024;
    let big_trace = json!({
        "traceparent": "x".repeat(max_ctx - 512),
        "trace_id": "y".repeat(600),
    });
    let err = build_request("action.code_scan", json!({"code": "ok"}), &big_trace)
        .and_then(|r| encode_bounded_request(&r))
        .unwrap_err();
    assert_eq!(err, "daemon_frame_limit");
}

#[test]
fn daemon_client_rejects_unsupported_and_intent_methods() {
    for method in [
        "intent.propose",
        "intent.propose_command",
        "daemon.health",
        "violations.query",
        "",
    ] {
        assert_eq!(
            build_request(method, json!({"text": "x"}), &json!({})).unwrap_err(),
            "invalid_daemon_request"
        );
        let crafted = DaemonRequest {
            method: method.to_owned(),
            params: json!({"text": "x"}),
            trace_context: None,
            compatibility: None,
        };
        assert_eq!(
            encode_bounded_request(&crafted).unwrap_err(),
            "invalid_daemon_request"
        );
    }
}
