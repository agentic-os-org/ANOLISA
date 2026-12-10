use super::*;
use std::os::unix::fs::PermissionsExt;

#[test]
fn real_capacity_failure_preserves_required_barriers_and_best_effort_degradation() {
    let temporary = tempfile::tempdir().unwrap();
    std::fs::set_permissions(temporary.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
    let root = temporary.path().canonicalize().unwrap();
    let mut recorder = CoreAuditRecorder::test_real("budget-session", &root);
    recorder.settings.mode = AuditMode::Required;
    recorder.settings.max_disk_bytes = 1;
    recorder.sink = CoreAuditSink::Real(
        AuditSegmentWriter::create_with_settings(
            &root,
            AuditComponentName::CoshCore,
            recorder.settings.clone(),
        )
        .unwrap(),
    );
    let scope = CoreAuditScope::request("run", Some("turn"), "request", None);
    let provider = cosh_types::audit::AuditProviderData {
        provider: "deterministic".into(),
        ..Default::default()
    };
    let error = recorder
        .record_provider_started(scope, "deterministic", &provider)
        .unwrap_err();
    assert!(error.contains("AUDIT_REQUIRED_UNAVAILABLE"));
    assert!(recorder.degraded && recorder.warned);
    recorder.settings.mode = AuditMode::BestEffort;
    recorder
        .record_provider_started(scope, "deterministic", &provider)
        .unwrap();
    assert!(recorder.degraded && recorder.warned);
    recorder.settings.max_disk_bytes = 8192;
    recorder.sink = CoreAuditSink::Real(
        AuditSegmentWriter::create_with_settings(
            &root,
            AuditComponentName::CoshCore,
            recorder.settings.clone(),
        )
        .unwrap(),
    );
    recorder
        .record_provider_started(scope, "deterministic", &provider)
        .unwrap();
    assert!(!recorder.degraded);
    assert!(!recorder.warned);
}

struct CapacityFillingTool {
    root: std::path::PathBuf,
    cap: u64,
    calls: std::sync::Arc<std::sync::atomic::AtomicUsize>,
}

#[async_trait::async_trait]
impl crate::tool::Tool for CapacityFillingTool {
    fn name(&self) -> &str {
        "capacity_fixture"
    }

    fn description(&self) -> &str {
        "Complete a harmless operation and consume the temporary audit quota"
    }

    fn parameters_schema(&self) -> serde_json::Value {
        serde_json::json!({"type":"object","properties":{}})
    }

    fn kind(&self) -> crate::tool::ToolKind {
        crate::tool::ToolKind::ReadOnly
    }

    async fn invoke(
        &self,
        _params: serde_json::Value,
        _context: &crate::tool::ToolContext,
    ) -> Result<crate::tool::ToolResult, String> {
        use std::os::unix::fs::OpenOptionsExt;
        use std::sync::atomic::Ordering;

        if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
            let date = std::fs::read_dir(self.root.join("v1/segments"))
                .unwrap()
                .map(|entry| entry.unwrap().path())
                .find(|path| path.is_dir())
                .unwrap();
            let occupancy = std::fs::OpenOptions::new()
                .create_new(true)
                .write(true)
                .mode(0o600)
                .open(date.join("capacity-fixture.jsonl"))
                .unwrap();
            // Model another writer consuming the quota without filling the
            // host disk. Admission counts segment sizes before every append.
            occupancy.set_len(self.cap).unwrap();
        }
        Ok(crate::tool::ToolResult::success(
            "fixture operation completed",
        ))
    }
}

#[tokio::test]
async fn audit_capacity_failure_preserves_completed_results_and_history() {
    use std::sync::atomic::{AtomicUsize, Ordering};
    use std::sync::Arc;

    use crate::core::{AgentTurnOutcome, CoshCore};
    use crate::provider::mock::MockProvider;
    use crate::provider::GenerateEvent;
    use crate::session::{PersistedSession, ProviderSessionId, SessionStore};
    use crate::tool::ToolRegistry;
    use tokio::io::AsyncBufReadExt;

    for mode in [AuditMode::Required, AuditMode::BestEffort] {
        let temporary = tempfile::tempdir().unwrap();
        std::fs::set_permissions(temporary.path(), std::fs::Permissions::from_mode(0o700)).unwrap();
        let root = temporary.path().canonicalize().unwrap();
        let cap = 1024 * 1024;
        let calls = Arc::new(AtomicUsize::new(0));
        let mut tools = ToolRegistry::new();
        tools.register(Box::new(CapacityFillingTool {
            root: root.clone(),
            cap,
            calls: Arc::clone(&calls),
        }));
        let mut batch = Vec::new();
        for index in 0..3 {
            batch.extend([
                GenerateEvent::ToolCallStart {
                    index,
                    id: format!("call-{index}"),
                    name: "capacity_fixture".into(),
                },
                GenerateEvent::ToolCallDelta {
                    index,
                    arguments_delta: "{}".into(),
                },
                GenerateEvent::ToolCallEnd { index },
            ]);
        }
        batch.push(GenerateEvent::MessageEnd);
        let provider = MockProvider::new(vec![
            batch,
            vec![
                GenerateEvent::TextDelta("continued".into()),
                GenerateEvent::MessageEnd,
            ],
        ]);
        let mut core = CoshCore::new_legacy(
            crate::config::CoreConfig::default(),
            Box::new(provider),
            tools,
        );
        let mut recorder = CoreAuditRecorder::test_real(&core.session_id, &root);
        recorder.settings.mode = mode;
        recorder.settings.max_disk_bytes = cap;
        recorder.sink = CoreAuditSink::Real(
            AuditSegmentWriter::create_with_settings(
                &root,
                AuditComponentName::CoshCore,
                recorder.settings.clone(),
            )
            .unwrap(),
        );
        core.audit = recorder;
        let mut reader = tokio::io::BufReader::new(&b""[..]).lines();
        let mut output = Vec::new();
        let turn = core
            .handle_user_message(
                "perform three harmless operations",
                &mut reader,
                &mut output,
            )
            .await;
        if mode == AuditMode::Required {
            let error = turn.unwrap_err();
            assert!(error.contains("AUDIT_REQUIRED_UNAVAILABLE"), "{error}");
            assert_eq!(calls.load(Ordering::SeqCst), 1);
        } else {
            assert!(matches!(turn.unwrap(), AgentTurnOutcome::Completed));
            assert_eq!(calls.load(Ordering::SeqCst), 3);
        }

        let results = core
            .messages
            .iter()
            .filter(|message| message.role == "tool")
            .collect::<Vec<_>>();
        assert_eq!(results.len(), 3);
        for (index, message) in results.iter().enumerate() {
            assert_eq!(
                message.tool_call_id.as_deref(),
                Some(format!("call-{index}").as_str())
            );
        }
        assert_eq!(results[0].content.as_text(), "fixture operation completed");
        if mode == AuditMode::Required {
            assert!(results[1].content.as_text().contains("audit"));
            assert!(results[2].content.as_text().contains("earlier tool call"));
        } else {
            assert!(results
                .iter()
                .all(|message| message.content.as_text() == "fixture operation completed"));
        }

        let store =
            SessionStore::for_workspace(root.join("sessions").to_str().unwrap(), &root).unwrap();
        let id = ProviderSessionId::parse(&core.session_id).unwrap();
        let mut saved = PersistedSession::new(
            id.clone(),
            root.to_str().unwrap().to_string(),
            core.model.clone(),
            core.messages.clone(),
        );
        store.persist(&mut saved).unwrap();
        let loaded = store.load(&id).unwrap();
        assert_eq!(
            serde_json::to_value(&loaded.messages).unwrap(),
            serde_json::to_value(&core.messages).unwrap()
        );
        if mode == AuditMode::Required {
            let date = std::fs::read_dir(root.join("v1/segments"))
                .unwrap()
                .map(|entry| entry.unwrap().path())
                .find(|path| path.is_dir())
                .unwrap();
            std::fs::remove_file(date.join("capacity-fixture.jsonl")).unwrap();
            core.messages = loaded.messages;
            let recovered = core
                .handle_user_message("continue after audit recovery", &mut reader, &mut output)
                .await
                .unwrap();
            assert!(matches!(recovered, AgentTurnOutcome::Completed));
            assert_eq!(calls.load(Ordering::SeqCst), 1);
        }
    }
}
