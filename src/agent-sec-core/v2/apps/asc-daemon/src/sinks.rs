//! Explicit-path event sink adapter for the daemon composition root.

use std::sync::Arc;

use asc_action_runtime::SecurityEventSink;
use asc_event_sink::ConfiguredSecurityEventSinks;
use asc_security_events::SecurityEvent;

/// Bridges the action runtime's port to configured durable event sinks.
#[derive(Clone)]
pub(crate) struct EventSinkAdapter {
    sinks: Arc<ConfiguredSecurityEventSinks>,
}

impl EventSinkAdapter {
    /// Wraps explicit-path configured sinks.
    pub(crate) fn new(sinks: Arc<ConfiguredSecurityEventSinks>) -> Self {
        Self { sinks }
    }
}

impl SecurityEventSink for EventSinkAdapter {
    fn write(&self, event: &SecurityEvent) {
        self.sinks.log_event(event);
    }
}

impl asc_daemon_core::AuthorizationReceiptSink for EventSinkAdapter {
    fn record(&self, event: &SecurityEvent) -> Result<(), asc_daemon_core::AuthorizationError> {
        self.sinks
            .record(event)
            .map_err(|_| asc_daemon_core::AuthorizationError::Storage)
    }
}

/// Telemetry is independent of the security-event destinations.
pub(crate) struct TelemetryAdapter(pub asc_event_sink::telemetry::TelemetryWriter);
impl asc_action_runtime::TelemetrySink for TelemetryAdapter {
    fn enabled(&self) -> bool {
        self.0.enabled()
    }
    fn write(
        &self,
        record: &asc_telemetry::TelemetryRecord,
    ) -> asc_action_runtime::TelemetryStatus {
        self.0.write(record)
    }
}

/// Safe diagnostics use stderr/journald without serializing capability payloads.
pub(crate) struct LifecycleDiagnostics<F>(pub F);
impl<F: Fn(&str) + Send + Sync> asc_action_runtime::DiagnosticSink for LifecycleDiagnostics<F> {
    fn record(&self, diagnostic: &asc_action_runtime::Diagnostic) {
        use asc_action_runtime::{Diagnostic, TelemetryStatus};
        let value = match diagnostic {
            Diagnostic::Started(action) => serde_json::json!({
                "component":"action_lifecycle", "phase":"started", "action":action.event_type()}),
            Diagnostic::Completed {
                action,
                succeeded,
                duration,
            } => serde_json::json!({
                "component":"action_lifecycle", "phase":"completed", "action":action.event_type(),
                "succeeded":succeeded, "duration_ms":duration.as_secs_f64() * 1000.0}),
            Diagnostic::Telemetry { action, status } => serde_json::json!({
                "component":"action_lifecycle", "phase":"telemetry", "action":action.event_type(),
                "status":match status { TelemetryStatus::Written => "written", TelemetryStatus::Skipped => "skipped", TelemetryStatus::Failed => "failed" }}),
            other => {
                let (action, code) = match other {
                    Diagnostic::AuditProjectionFailed(action) => {
                        (action, "audit_projection_failed")
                    }
                    Diagnostic::AuditAttempted(action) => (action, "audit_attempted"),
                    Diagnostic::AuditSinkFailed(action) => (action, "audit_sink_failed"),
                    Diagnostic::TelemetryFailed(action) => (action, "telemetry_failed"),
                    _ => return,
                };
                serde_json::json!({"component":"action_lifecycle", "action":action.event_type(), "code":code})
            }
        };
        // Diagnostics cannot turn successful scanning into a broken-stderr panic.
        (self.0)(&value.to_string());
    }
}

/// Foreground observability storage reports failure to its caller.
pub(crate) struct ObservabilitySinkAdapter(pub Arc<asc_event_sink::ConfiguredObservabilitySinks>);

impl asc_daemon_core::ObservabilitySink for ObservabilitySinkAdapter {
    fn write(
        &self,
        record: &asc_observability::ObservabilityRecord,
        uid: u32,
    ) -> Result<(), asc_daemon_core::ObservabilityWriteError> {
        self.0
            .record(record, uid)
            .map_err(|_| asc_daemon_core::ObservabilityWriteError::Storage)
    }
}

/// Keeps both storage lifecycles alive through transport and blocking-task drain.
pub(crate) struct DurableSinks {
    pub security: Arc<asc_event_sink::ConfiguredSecurityEventSinks>,
    pub observability: Arc<asc_event_sink::ConfiguredObservabilitySinks>,
}

/// The durable sinks plus the shutdown decisions about the final passes.
///
/// Both final passes are skipped when the retention task failed to join:
/// its blocking attempt covers both stores, so an orphaned pass may still
/// hold either store's mutex when the join times out. Both gated
/// maintenance passes must
/// finish by `final_pass_deadline` and are skipped when the remaining stop
/// budget cannot fit them (`None` runs them without a deadline).
pub(crate) struct ShutdownPlan {
    sinks: DurableSinks,
    final_passes: bool,
    final_pass_deadline: Option<std::time::Instant>,
}

impl ShutdownPlan {
    /// Builds a plan from the retention join outcome.
    ///
    /// `final_passes` is `true` only when the retention task joined within
    /// the shared stop deadline (or never started). The final passes must
    /// finish by `final_pass_deadline`.
    pub(crate) fn new(
        sinks: DurableSinks,
        final_passes: bool,
        final_pass_deadline: Option<std::time::Instant>,
    ) -> Self {
        Self {
            sinks,
            final_passes,
            final_pass_deadline,
        }
    }

    /// Both sink lifecycles close (no retention task is outstanding).
    pub(crate) fn full(sinks: DurableSinks) -> Self {
        Self::new(sinks, true, None)
    }

    /// Closes what the shutdown decision still allows.
    ///
    /// Both final passes run only when the retention task joined within
    /// the shared stop deadline: the task owns one blocking attempt that
    /// covers both stores, so an orphaned pass may still hold either
    /// store's mutex when the join times out. Both are skipped when the
    /// remaining stop budget cannot fit them.
    pub(crate) fn close(&self) {
        if self.final_passes {
            self.sinks
                .observability
                .close_with_deadline(self.final_pass_deadline);
            self.sinks
                .security
                .close_with_deadline(self.final_pass_deadline);
        }
    }
}

#[cfg(test)]
mod tests {
    use asc_event_sink::ConfiguredObservabilitySinks;
    use asc_observability::ObservabilityRecord;
    use serde_json::json;

    use super::*;

    /// Warms both sink lifecycles so each close leaves an observable trace
    /// (the `.maintenance` gate marker next to its database).
    fn warmed_sinks() -> (tempfile::TempDir, DurableSinks) {
        let dir = tempfile::tempdir().expect("temp dir");
        let security = Arc::new(asc_event_sink::ConfiguredSecurityEventSinks::new(
            dir.path().join("security.jsonl"),
            dir.path().join("security.db"),
        ));
        let observability = Arc::new(ConfiguredObservabilitySinks::new(
            dir.path().join("observability.jsonl"),
            dir.path().join("observability.db"),
        ));
        security.warm_sqlite().expect("warm security sqlite");
        let record = ObservabilityRecord::from_json_value(&json!({
            "hook": "before_agent_run",
            "observedAt": "2026-01-01T00:00:00Z",
            "metadata": {"sessionId": "s-1", "runId": "r-1"},
            "metrics": {"prompt": "x"},
        }))
        .expect("observability record");
        observability
            .record(&record, 1000)
            .expect("record one event");
        (
            dir,
            DurableSinks {
                security,
                observability,
            },
        )
    }

    #[test]
    fn authorization_receipt_preserves_the_original_denial_in_both_stores() {
        use asc_daemon::authorization::PapAuthorizationPolicy;
        use asc_daemon_core::{AuthorizationService, PeerCredentials};
        use asc_daemon_protocol::authorization::{
            DecisionVerdict, ExecutionReceipt, ExecutionResult, OsAuthorizationRequest,
        };
        use asc_pap::PapService;
        use asc_policy_repository_sqlite::SqlitePolicyRepository;
        use asc_policy_types::{authoring::PolicySource, cedar::CedarPolicySource};

        let (dir, sinks) = warmed_sinks();
        let pap = PapService::new(Arc::new(SqlitePolicyRepository::temporary().unwrap()));
        let policy = pap.create_policy("baseline", &PolicySource::Cedar(CedarPolicySource {
            schema: asc_policy_cedar::schema::embedded_reference(),
            text: r#"@id("R4") @message("Launch restricted.")
                forbid(principal is SecCore::Subject, action == SecCore::Action::"process.spawn", resource);"#.into(),
        })).unwrap();
        let service = AuthorizationService::new(
            Arc::new(PapAuthorizationPolicy::new(pap.clone())),
            Arc::new(EventSinkAdapter::new(sinks.security)),
        );
        let peer = PeerCredentials::new(1000, 1000, 1234);
        let request = OsAuthorizationRequest::new("r1".into(), serde_json::from_value(json!({
            "execution_id":"e1", "agent":{"agentType":"cosh"},
            "launch":{"program":"true","resolved_program":"/usr/bin/true","args":[],"cwd":"/work"},
            "requested_permissions":{"version":1,"filesystem":{"default":"deny","rules":[]},
                "execution":{"deny_paths":[]},"network":{"mode":"off"}}
        })).unwrap());
        let decision = service.evaluate(peer, &request, 100).unwrap();
        assert_eq!(decision.verdict, DecisionVerdict::Deny);
        assert_eq!(decision.reason, "Launch restricted.");
        pap.delete_policy_revision(&policy.policy_id, policy.revision)
            .unwrap();
        // Force the cache to retire the old runtime before its receipt arrives.
        let mut next = request.clone();
        next.request_id = "r2".into();
        next.context.execution_id = "e2".into();
        let current = service.evaluate(peer, &next, 101).unwrap();
        assert_ne!(current.policy_version, decision.policy_version);
        let receipt = ExecutionReceipt {
            decision_id: decision.decision_id,
            request_id: decision.request_id,
            execution_id: decision.execution_id,
            approval: None,
            result: ExecutionResult::default(),
            recorded_at: 101,
        };
        assert!(service.report(peer, &receipt).unwrap().recorded);

        let event: serde_json::Value =
            serde_json::from_slice(&std::fs::read(dir.path().join("security.jsonl")).unwrap())
                .unwrap();
        let db = rusqlite::Connection::open(dir.path().join("security.db")).unwrap();
        let stored: String = db
            .query_row(
                "SELECT details FROM security_events WHERE event_type = 'authorization_receipt'",
                [],
                |row| row.get(0),
            )
            .unwrap();
        let details: serde_json::Value = serde_json::from_str(&stored).unwrap();
        assert_eq!(details, event["details"]);
        assert_eq!(details["policy_version"], decision.policy_version);
        assert_eq!(
            details["denial"],
            json!({
                "reason_code": "explicit_forbid", "message": decision.reason,
                "matched_rules": [{
                    "action": "process.spawn", "policy_id": policy.policy_id, "revision": policy.revision,
                    "statement_id": "policy0", "rule_id": "R4"
                }],
                "omitted_rules": 0
            })
        );
    }

    // DJOB-RET-013: a retention join timeout skips both final passes - the
    // retention task owns one blocking attempt per pass across both stores,
    // so an orphaned pass may still hold either store's mutex.
    #[test]
    fn a_retention_join_timeout_skips_both_final_passes() {
        let (dir, sinks) = warmed_sinks();
        let plan = ShutdownPlan::new(sinks, false, None);
        plan.close();
        assert!(
            !dir.path().join("security.db.maintenance").exists(),
            "the security final pass must be skipped"
        );
        assert!(
            !dir.path().join("observability.db.maintenance").exists(),
            "the observability final pass must be skipped too"
        );
    }

    #[test]
    fn a_joined_retention_task_closes_both_sink_lifecycles() {
        let (dir, sinks) = warmed_sinks();
        let plan = ShutdownPlan::full(sinks);
        plan.close();
        assert!(
            dir.path().join("security.db.maintenance").exists(),
            "the security final pass must run"
        );
        assert!(
            dir.path().join("observability.db.maintenance").exists(),
            "the observability close must run"
        );
    }
}
