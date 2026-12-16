use serde_json::json;
use tokenless_protocol::*;

fn attribution() -> Attribution {
    Attribution {
        agent_id: "codex".into(),
        session_id: Some("session-1".into()),
        tool_use_id: Some("call-1".into()),
    }
}

fn requests() -> Vec<RequestEnvelope> {
    vec![
        RequestEnvelope {
            attribution: attribution(),
            request: Request::BeforeModel(BeforeModelRequest {
                tools: vec![json!({"name": "read"})],
                visible_context: json!({"messages": []}),
                capabilities: BeforeModelCapabilities {
                    replace_tools: true,
                    recovery: tokenless_protocol::RecoveryMethod::Shell,
                },
            }),
        },
        RequestEnvelope {
            attribution: attribution(),
            request: Request::PreTool(PreToolRequest {
                tool_name: "Bash".into(),
                arguments: json!({"command": "git status"}),
                command_field: "command".into(),
                capabilities: PreToolCapabilities {
                    replace_arguments: true,
                    block_and_suggest: false,
                    post_tool_replacement: PostToolReplacementCapability::FullRetrievable,
                },
            }),
        },
        RequestEnvelope {
            attribution: attribution(),
            request: Request::PostTool(PostToolRequest {
                result_kind: ResultKind::Tool,
                tool_name: "Bash".into(),
                content: "{}".into(),
                status: ToolResultStatus::Success,
                content_origin: ContentOrigin::CommandOutput,
                command: None,
                output_optimization: OutputOptimization::None,
                capabilities: PostToolCapabilities {
                    replace_output: true,
                    recovery: tokenless_protocol::RecoveryMethod::None,
                    replace_with_text: true,
                },
                exit_code: None,
                stderr: None,
                original_command: None,
                cwd: None,
            }),
        },
        RequestEnvelope {
            attribution: attribution(),
            request: Request::Retrieve(RetrieveRequest {
                hash_or_marker: "0123456789abcdef01234567".into(),
                visible_markers: vec!["0123456789abcdef01234567".into()],
            }),
        },
    ]
}

#[test]
fn all_request_operations_round_trip_with_fixed_envelope() {
    for request in requests() {
        let json = request.to_json().unwrap();
        let value: serde_json::Value = serde_json::from_str(&json).unwrap();
        assert_eq!(value["protocol_version"], 2);
        assert_eq!(value["operation"], request.request.operation().wire_str());
        assert!(value.get("input").is_some());
        assert!(value.get("result").is_none());
        assert_eq!(RequestEnvelope::from_json(&json).unwrap(), request);
    }
}

#[test]
fn all_response_operations_round_trip_with_fixed_envelope() {
    let responses = [
        Response::BeforeModel(BeforeModelResponse {
            tools: vec![],
            visible_markers: vec![],
        }),
        Response::PreTool(PreToolResponse {
            arguments: json!({}),
            action: PreToolAction::Passthrough,
            output_optimization: OutputOptimization::None,
        }),
        Response::PostTool(PostToolResponse {
            output: "{}".into(),
            disposition: Disposition::Applied,
            content_type: Some(ContentType::Json),
            applied_operations: vec![
                AppliedOperation::TerminalCleanup,
                AppliedOperation::BuildLogReduction,
                AppliedOperation::JsonCleanup,
                AppliedOperation::JsonRecordReduction,
                AppliedOperation::JsonTruncation,
                AppliedOperation::Toon,
            ],
            recoverability: Recoverability::Lossless,
            before_tokens: 10,
            after_tokens: 4,
            stash_keys: vec![],
            tokenizer_id: TOKENIZER_ID.into(),
            additional_context: None,
        }),
        Response::Retrieve(RetrieveResponse {
            hash: "0123456789abcdef01234567".into(),
            payload: "payload".into(),
        }),
    ];
    for response in responses {
        let envelope = ResponseEnvelope {
            attribution: attribution(),
            response,
        };
        let json = envelope.to_json().unwrap();
        let value: serde_json::Value = serde_json::from_str(&json).unwrap();
        assert_eq!(value["protocol_version"], 2);
        assert!(value.get("result").is_some());
        assert!(value.get("input").is_none());
        assert_eq!(ResponseEnvelope::from_json(&json).unwrap(), envelope);
        if matches!(envelope.response, Response::PostTool(_)) {
            assert_eq!(
                value["result"]["applied_operations"]
                    .as_array()
                    .unwrap()
                    .iter()
                    .filter(|operation| operation.as_str() == Some("build_log_reduction"))
                    .count(),
                1
            );
            let mut unknown = value;
            unknown["result"]["applied_operations"] = json!(["unknown_operation"]);
            assert!(matches!(
                ResponseEnvelope::from_json(&unknown.to_string()),
                Err(ProtocolError::Malformed(_))
            ));
        }
    }
}

#[test]
fn record_reduction_has_a_stable_wire_name() {
    assert_eq!(
        serde_json::to_string(&AppliedOperation::JsonRecordReduction).unwrap(),
        r#""json_record_reduction""#
    );
    assert_eq!(
        serde_json::to_string(&AppliedOperation::TerminalCleanup).unwrap(),
        r#""terminal_cleanup""#
    );
    assert_eq!(
        serde_json::to_string(&AppliedOperation::BuildLogReduction).unwrap(),
        r#""build_log_reduction""#
    );
    assert_eq!(
        AppliedOperation::JsonRecordReduction.wire_str(),
        "json_record_reduction"
    );
}

#[test]
fn content_operations_have_stable_wire_names() {
    for (operation, name) in [
        (AppliedOperation::BuildLogReduction, "build_log_reduction"),
        (AppliedOperation::TabularCompaction, "tabular_compaction"),
        (AppliedOperation::SearchPathSharing, "search_path_sharing"),
        (AppliedOperation::DiffReduction, "diff_reduction"),
        (AppliedOperation::VcsStatusReduction, "vcs_status_reduction"),
        (AppliedOperation::VcsLogReduction, "vcs_log_reduction"),
        (AppliedOperation::HtmlExtraction, "html_extraction"),
        (
            AppliedOperation::BrowserSnapshotReduction,
            "browser_snapshot_reduction",
        ),
        (
            AppliedOperation::TabularRowReduction,
            "tabular_row_reduction",
        ),
    ] {
        assert_eq!(operation.wire_str(), name);
        let serialized = serde_json::to_string(&operation).unwrap();
        assert_eq!(serialized, format!("\"{name}\""));
        assert_eq!(
            serde_json::from_str::<AppliedOperation>(&serialized).unwrap(),
            operation
        );
    }
}

#[test]
fn browser_snapshot_content_type_has_a_stable_wire_name() {
    let serialized = serde_json::to_string(&ContentType::BrowserSnapshot).unwrap();
    assert_eq!(serialized, "\"browser_snapshot\"");
    assert_eq!(ContentType::BrowserSnapshot.wire_str(), "browser_snapshot");
    assert_eq!(
        serde_json::from_str::<ContentType>(&serialized).unwrap(),
        ContentType::BrowserSnapshot
    );
}

#[test]
fn vcs_status_content_type_has_a_stable_wire_name() {
    let serialized = serde_json::to_string(&ContentType::VcsStatus).unwrap();
    assert_eq!(serialized, "\"vcs_status\"");
    assert_eq!(ContentType::VcsStatus.wire_str(), "vcs_status");
    assert_eq!(
        serde_json::from_str::<ContentType>(&serialized).unwrap(),
        ContentType::VcsStatus
    );
}

#[test]
fn vcs_log_content_type_has_a_stable_wire_name() {
    let serialized = serde_json::to_string(&ContentType::VcsLog).unwrap();
    assert_eq!(serialized, "\"vcs_log\"");
    assert_eq!(ContentType::VcsLog.wire_str(), "vcs_log");
    assert_eq!(
        serde_json::from_str::<ContentType>(&serialized).unwrap(),
        ContentType::VcsLog
    );
}

#[test]
fn operation_payloads_are_isolated_and_strict() {
    let mut value: serde_json::Value =
        serde_json::from_str(&requests()[0].to_json().unwrap()).unwrap();
    value["input"]["command_field"] = json!("command");
    assert!(RequestEnvelope::from_json(&value.to_string()).is_err());

    let mut value: serde_json::Value =
        serde_json::from_str(&requests()[0].to_json().unwrap()).unwrap();
    value["input"]["retrieve_tool_name"] = json!("tokenless_retrieve");
    assert!(RequestEnvelope::from_json(&value.to_string()).is_err());

    let mut value: serde_json::Value =
        serde_json::from_str(&requests()[0].to_json().unwrap()).unwrap();
    value["input"]["capabilities"]["publish_retrieve_tool"] = json!(true);
    assert!(RequestEnvelope::from_json(&value.to_string()).is_err());

    let mut value: serde_json::Value =
        serde_json::from_str(&requests()[2].to_json().unwrap()).unwrap();
    value["unexpected"] = json!(true);
    assert!(RequestEnvelope::from_json(&value.to_string()).is_err());

    let mut value: serde_json::Value =
        serde_json::from_str(&requests()[2].to_json().unwrap()).unwrap();
    value["attribution"]["unexpected"] = json!(true);
    assert!(RequestEnvelope::from_json(&value.to_string()).is_err());

    let response = ResponseEnvelope {
        attribution: attribution(),
        response: Response::Retrieve(RetrieveResponse {
            hash: "0123456789abcdef01234567".into(),
            payload: "payload".into(),
        }),
    };
    let mut value: serde_json::Value = serde_json::from_str(&response.to_json().unwrap()).unwrap();
    value["result"]["unexpected"] = json!(true);
    assert!(ResponseEnvelope::from_json(&value.to_string()).is_err());

    let response = ResponseEnvelope {
        attribution: attribution(),
        response: Response::BeforeModel(BeforeModelResponse {
            tools: vec![],
            visible_markers: vec![],
        }),
    };
    let mut value: serde_json::Value = serde_json::from_str(&response.to_json().unwrap()).unwrap();
    value["result"]["retrieve_tool"] = json!(null);
    assert!(ResponseEnvelope::from_json(&value.to_string()).is_err());
}

#[test]
fn protocol_v1_is_rejected_before_shape_validation() {
    let error = RequestEnvelope::from_json(
        r#"{"protocol_version":1,"content":"x","agent_id":"a","seam":"post_tool"}"#,
    )
    .unwrap_err();
    assert!(matches!(
        error,
        ProtocolError::UnsupportedVersion { found: 1 }
    ));
}

#[test]
fn old_and_future_envelopes_are_rejected() {
    let response = ResponseEnvelope {
        attribution: attribution(),
        response: Response::Retrieve(RetrieveResponse {
            hash: "0123456789abcdef01234567".into(),
            payload: "payload".into(),
        }),
    };
    for version in [1, 3] {
        for request in requests() {
            let mut value: serde_json::Value =
                serde_json::from_str(&request.to_json().unwrap()).unwrap();
            value["protocol_version"] = json!(version);
            assert!(matches!(
                RequestEnvelope::from_json(&value.to_string()),
                Err(ProtocolError::UnsupportedVersion { found }) if found == version
            ));
        }
        let mut value: serde_json::Value =
            serde_json::from_str(&response.to_json().unwrap()).unwrap();
        value["protocol_version"] = json!(version);
        assert!(matches!(
            ResponseEnvelope::from_json(&value.to_string()),
            Err(ProtocolError::UnsupportedVersion { found }) if found == version
        ));
    }
}

#[test]
fn response_operation_must_match_request() {
    let response = ResponseEnvelope {
        attribution: attribution(),
        response: Response::Retrieve(RetrieveResponse {
            hash: "0123456789abcdef01234567".into(),
            payload: "payload".into(),
        }),
    };
    assert!(matches!(
        response.ensure_operation(Operation::PostTool),
        Err(ProtocolError::OperationMismatch { .. })
    ));
}

#[test]
fn v2_backward_compatible_optional_fields_and_replacement_capabilities_round_trip() {
    let legacy_pre_tool = r#"{
        "protocol_version": 2,
        "operation": "pre_tool",
        "attribution": {"agent_id": "legacy"},
        "input": {
            "tool_name": "Bash",
            "arguments": {"command": "git status"},
            "command_field": "command",
            "capabilities": {"replace_arguments": true, "block_and_suggest": false}
        }
    }"#;
    let parsed = RequestEnvelope::from_json(legacy_pre_tool).unwrap();
    let Request::PreTool(pre) = &parsed.request else {
        panic!("expected pre_tool");
    };
    assert_eq!(
        pre.capabilities.post_tool_replacement,
        PostToolReplacementCapability::FullRetrievable
    );
    let reserialized: serde_json::Value = serde_json::from_str(&parsed.to_json().unwrap()).unwrap();
    assert!(
        reserialized["input"]["capabilities"]
            .get("post_tool_replacement")
            .is_none()
    );

    for cap in [
        PostToolReplacementCapability::FullRetrievable,
        PostToolReplacementCapability::LosslessOnly,
        PostToolReplacementCapability::None,
    ] {
        let env = RequestEnvelope {
            attribution: attribution(),
            request: Request::PreTool(PreToolRequest {
                tool_name: "Bash".into(),
                arguments: json!({"command": "cargo test"}),
                command_field: "command".into(),
                capabilities: PreToolCapabilities {
                    replace_arguments: true,
                    block_and_suggest: false,
                    post_tool_replacement: cap,
                },
            }),
        };
        let wire = env.to_json().unwrap();
        assert_eq!(RequestEnvelope::from_json(&wire).unwrap(), env);
    }

    let legacy_post_tool = r#"{
        "protocol_version": 2,
        "operation": "post_tool",
        "attribution": {"agent_id": "legacy"},
        "input": {
            "result_kind": "tool",
            "tool_name": "Bash",
            "content": "ok",
            "status": "success",
            "content_origin": "command_output",
            "output_optimization": "none",
            "capabilities": {"replace_output": true, "recovery": {"kind": "none"}, "replace_with_text": true}
        }
    }"#;
    let parsed_post = RequestEnvelope::from_json(legacy_post_tool).unwrap();
    let Request::PostTool(post) = &parsed_post.request else {
        panic!("expected post_tool");
    };
    assert_eq!(post.exit_code, None);
    assert_eq!(post.stderr, None);
    assert_eq!(post.original_command, None);
    assert_eq!(post.cwd, None);

    let full_post = RequestEnvelope {
        attribution: attribution(),
        request: Request::PostTool(PostToolRequest {
            result_kind: ResultKind::Tool,
            tool_name: "Bash".into(),
            content: "stdout".into(),
            status: ToolResultStatus::Error,
            content_origin: ContentOrigin::CommandOutput,
            command: Some("cargo test".into()),
            output_optimization: OutputOptimization::None,
            capabilities: PostToolCapabilities {
                replace_output: true,
                recovery: RecoveryMethod::Shell,
                replace_with_text: true,
            },
            exit_code: Some(101),
            stderr: Some("error[E0308]".into()),
            original_command: Some("cargo test".into()),
            cwd: Some("/workspace".into()),
        }),
    };
    let wire = full_post.to_json().unwrap();
    assert_eq!(RequestEnvelope::from_json(&wire).unwrap(), full_post);

    let mut invalid: serde_json::Value = serde_json::from_str(&wire).unwrap();
    invalid["input"]["unknown_extra"] = json!(1);
    assert!(RequestEnvelope::from_json(&invalid.to_string()).is_err());
}
