//! Bounded metadata chains using the existing durable journal storage contract.

pub(crate) mod shadow;
pub(crate) mod source;
mod stop;

use aw_core::{
    journal::FileJournal,
    ports::{Journal, JournalError},
};
use aw_host::{CallRecord, Failure, FailureAction, Invocation, Method, StepOutput};
use serde_json::{json, Value};
use std::{
    collections::VecDeque,
    fs,
    os::unix::fs::MetadataExt,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Mutex,
    },
};

use crate::{rejected, Result};

const MAX_AUDIT_QUERY_BYTES: u64 = 1024 * 1024;

pub(crate) struct Audit {
    journal: Mutex<FileJournal>,
    pub(crate) shadow: shadow::Journal,
    directory: PathBuf,
    pub(crate) source_id: String,
    failed: AtomicBool,
    recent: Mutex<VecDeque<Value>>,
    #[cfg(test)]
    started_appends: std::sync::atomic::AtomicUsize,
    /// Test-only boundary after the idle check and before the durable activation write.
    #[cfg(test)]
    pub(crate) activation_gate: Mutex<()>,
    /// Test-only proof that activation reached the blocked durable-write boundary.
    #[cfg(test)]
    pub(crate) activation_appends: std::sync::atomic::AtomicUsize,
    /// Test-only terminal-write failure: 1 before writing, 2 after writing.
    #[cfg(test)]
    pub(crate) activation_failure: std::sync::atomic::AtomicUsize,
    /// Test-only observed-fact terminal failure: 1 before writing, 2 after writing.
    #[cfg(test)]
    pub(crate) fact_close_failure: std::sync::atomic::AtomicUsize,
    /// Test-only callback arrivals before the invocation and fact locks.
    #[cfg(test)]
    pub(crate) observation_attempts: std::sync::atomic::AtomicUsize,
}

impl Audit {
    /// Hold durable mutation while testing admission across delayed writes.
    #[cfg(test)]
    pub(crate) fn hold_journal(&self) -> std::sync::MutexGuard<'_, FileJournal> {
        self.journal.lock().unwrap()
    }

    /// Count start-record attempts before taking the durable-write lock.
    #[cfg(test)]
    pub(crate) fn started_appends(&self) -> usize {
        self.started_appends.load(Ordering::Acquire)
    }

    pub(crate) fn new(directory: &Path) -> Result<Self> {
        // Compile contracts before admission so schema setup cannot consume Hook budgets.
        crate::public_projection::registry()?;
        check_directory(directory)?;
        let journal = FileJournal::new(directory).map_err(|_| rejected("audit_open"))?;
        Ok(Self {
            journal: Mutex::new(journal),
            shadow: shadow::Journal::new(directory.join("shadow")),
            directory: directory.into(),
            source_id: source::initialize(directory)?,
            failed: AtomicBool::new(false),
            recent: Mutex::new(VecDeque::new()),
            #[cfg(test)]
            started_appends: std::sync::atomic::AtomicUsize::new(0),
            #[cfg(test)]
            activation_gate: Mutex::new(()),
            #[cfg(test)]
            activation_appends: std::sync::atomic::AtomicUsize::new(0),
            #[cfg(test)]
            activation_failure: std::sync::atomic::AtomicUsize::new(0),
            #[cfg(test)]
            fact_close_failure: std::sync::atomic::AtomicUsize::new(0),
            #[cfg(test)]
            observation_attempts: std::sync::atomic::AtomicUsize::new(0),
        })
    }

    pub(crate) fn healthy(&self) -> bool {
        !self.failed.load(Ordering::Acquire)
    }

    fn mutate(
        &self,
        lifecycle: bool,
        action: impl FnOnce(&mut FileJournal) -> std::result::Result<Value, JournalError>,
    ) -> Result<Value> {
        let mut journal = self
            .journal
            .lock()
            .map_err(|_| rejected("audit_unavailable"))?;
        if !self.healthy() {
            return Err(rejected("audit_unavailable"));
        }
        action(&mut journal).map_err(|error| {
            if lifecycle && matches!(error, JournalError::AlreadyClaimed) {
                return rejected("native_event_closed");
            }
            self.failed.store(true, Ordering::Release);
            rejected("audit_unavailable")
        })
    }

    pub(crate) fn claim(&self, key: &str, record: Value) -> Result<Value> {
        self.mutate(false, |journal| journal.claim(key, &record))
    }

    /// Reserve a stable lifecycle identity within this Service/instance generation.
    /// The already-required journal is the exact receipt after its lease is retired.
    pub(crate) fn lifecycle_claimed(&self, key: &str) -> Result<bool> {
        match fs::symlink_metadata(self.directory.join(format!("{key}.jsonl"))) {
            Ok(_) => Ok(true),
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => Ok(false),
            Err(error) => Err(error.into()),
        }
    }

    pub(crate) fn claim_lifecycle(&self, key: &str, record: Value) -> Result<Value> {
        self.mutate(true, |journal| journal.claim(key, &record))
    }

    pub(crate) fn obligation(
        &self,
        key: &str,
        update: aw_host::ObligationUpdate<'_>,
    ) -> Result<Value> {
        self.append(
            key,
            json!({
                "phase":"obligation", "kind":update.kind, "operation":update.operation,
                "candidate_id":update.candidate_id, "status":update.status,
                "call":call(update.record),
            }),
        )
    }

    // Optional chains can fail independently of the synchronous execution journal.
    pub(crate) fn claim_observation(&self, key: &str, record: Value) -> Result<Value> {
        self.journal
            .lock()
            .map_err(|_| rejected("observation_audit_unavailable"))?
            .claim(key, &record)
            .map_err(|_| rejected("observation_audit_unavailable"))
    }

    pub(crate) fn append_observation(&self, key: &str, mut record: Value) -> Result<Value> {
        record["createdAt"] = json!(crate::runtime::facts::timestamp()?);
        self.journal
            .lock()
            .map_err(|_| rejected("observation_audit_unavailable"))?
            .append(key, &record)
            .map_err(|_| rejected("observation_audit_unavailable"))
    }

    pub(crate) fn append(&self, key: &str, mut record: Value) -> Result<Value> {
        #[cfg(test)]
        if record["phase"] == "started" {
            self.started_appends.fetch_add(1, Ordering::Release);
        }
        #[cfg(test)]
        let _activation = if record["phase"] == "activating" {
            self.activation_appends.fetch_add(1, Ordering::Release);
            Some(self.activation_gate.lock().unwrap())
        } else {
            None
        };
        if record.is_object() {
            record["createdAt"] = json!(crate::runtime::facts::timestamp()?);
        }
        self.mutate(false, |journal| {
            #[cfg(test)]
            let failure = if record["phase"] == "closed" && record["status"] == "active" {
                self.activation_failure.load(Ordering::Acquire)
            } else if record["phase"] == "closed" && record["status"] == "observed" {
                self.fact_close_failure.load(Ordering::Acquire)
            } else {
                0
            };
            #[cfg(test)]
            if failure == 1 {
                return Err(std::io::Error::other("terminal audit write failed").into());
            }
            let written = journal.append(key, &record)?;
            #[cfg(test)]
            if failure == 2 {
                return Err(std::io::Error::other("terminal audit acknowledgement failed").into());
            }
            if record["phase"] == "completed" {
                // Presentation is best effort and cannot turn a durable successful
                // write into an event failure. Keep the journal lock until publication
                // so concurrent completions retain durable order; readers clone 20 items.
                if let Ok(mut recent) = self.recent.lock() {
                    let call = &record["call"];
                    recent.push_front(json!({"kind":record["kind"],"provider":call["provider"],"step_id":call["step_id"],
                        "method":call["method"],"elapsed_ms":call["elapsed_ms"],
                        "status":record["status"],"failure":record["failure"],
                        "failure_action":record["failure_action"],"policy_block":record["policy_block"]}));
                    recent.truncate(20);
                }
            }
            Ok(written)
        })
    }

    pub(crate) fn recent(&self) -> Result<Value> {
        let recent = self
            .recent
            .lock()
            .map_err(|_| rejected("audit_unavailable"))?;
        Ok(json!({"scope":"service_generation","limit":20,"items":*recent}))
    }

    pub(crate) fn release(&self, key: &str) {
        if let Ok(mut journal) = self.journal.lock() {
            journal.release(key);
        }
    }

    pub(crate) fn read(&self, key: &str) -> Result<Value> {
        if key.len() != 64
            || !key
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
        {
            return Err(rejected("invalid_audit_key"));
        }
        // A well-formed key without a journal is an unknown handle, not a
        // service failure; every other stat error keeps propagating as one.
        let metadata = match fs::symlink_metadata(self.directory.join(format!("{key}.jsonl"))) {
            Ok(metadata) => metadata,
            Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
                return Err(rejected("unknown_audit_key"));
            }
            Err(error) => return Err(error.into()),
        };
        if !metadata.is_file() || metadata.len() > MAX_AUDIT_QUERY_BYTES {
            return Err(rejected("audit_query_limit"));
        }
        let records = self
            .journal
            .lock()
            .map_err(|_| rejected("audit_unavailable"))?
            .read(key)
            .map_err(|_| rejected("audit_invalid"))?;
        let terminal = records
            .last()
            .is_some_and(|record| record["record"]["phase"] == "closed");
        let mut result = json!({"records": records, "terminal": terminal});
        if let Some(records) = self
            .shadow
            .read(key, MAX_AUDIT_QUERY_BYTES - metadata.len())
        {
            result["shadow_records"] = json!(records);
        }
        Ok(result)
    }
}

fn check_directory(directory: &Path) -> Result<()> {
    if let Ok(metadata) = fs::symlink_metadata(directory) {
        // SAFETY: geteuid has no pointer arguments or preconditions.
        if !metadata.is_dir()
            || metadata.uid() != unsafe { libc::geteuid() }
            || metadata.mode() & 0o7777 != 0o700
        {
            return Err(rejected("unsafe_audit_directory"));
        }
    }
    Ok(())
}

pub(crate) fn call(record: &CallRecord) -> Value {
    use std::os::unix::process::ExitStatusExt;
    json!({
        "request_id": record.request_id,
        "provider": record.provider,
        "method": match record.method { Method::Describe => "describe", Method::ValidateConfig => "validate_config", Method::Invoke => "invoke", Method::NativeHook => "native_hook", Method::ExecuteObligation => "execute_obligation" },
        "host_event_id": record.event_id,
        "step_id": record.step_id,
        "elapsed_ms": record.elapsed.as_millis().min(u128::from(u32::MAX)) as u32,
        "process": record.process.as_ref().map(|process| json!({
            "exit_code": process.status.code(), "signal": process.status.signal(),
            "stdin_bytes": process.input_bytes_written, "stdout_bytes": process.stdout_bytes,
            "stderr_bytes": process.stderr.len(),
        })),
    })
}

pub(crate) fn shadow_reply() -> Value {
    json!({
        "kind":"skipped", "status":"ok", "failure":null, "failure_action":null,
        "effects":[], "call":{"process":null},
    })
}

pub(crate) fn failure_kind(error: &Failure) -> &'static str {
    match error {
        Failure::NativeEnvironment(_) => "native_environment",
        Failure::Transport(_) => "transport",
        Failure::Exit => "exit",
        Failure::IncompleteInput => "incomplete_input",
        Failure::Provider { .. } => "provider",
        Failure::Protocol(_) => "protocol",
        Failure::Decision(_) => "decision",
    }
}

pub(crate) fn invocation(value: Invocation) -> (Value, Value) {
    let metadata = call(&value.record);
    let skipped = matches!(value.result, Ok(StepOutput::Skipped));
    let native = !skipped && value.record.method == Method::NativeHook;
    let mut native_output = Value::Null;
    // Preserve the executor distinction needed for report recovery. Cleanup
    // errors take precedence in aw-exec, and cancellation never authorizes delivery.
    let failure_detail = match &value.result {
        Err(Failure::Transport(error)) => Some(match error {
            aw_exec::Error::DeadlineExceeded => "deadline_exceeded",
            aw_exec::Error::Cancelled => "cancelled",
            aw_exec::Error::Cleanup { .. } => "cleanup",
            _ => "other",
        }),
        Err(Failure::Decision(code)) => Some(*code),
        _ => None,
    };
    let (status, effects, failure) = match value.result {
        Ok(StepOutput::Skipped) => ("ok", json!([]), None),
        Ok(StepOutput::Provider(outcome)) => ("ok", outcome.as_value()["effects"].clone(), None),
        Ok(StepOutput::Native(output)) => {
            use std::os::unix::process::ExitStatusExt;
            native_output = json!({"stdout": output.stdout, "stderr": output.stderr,
                "exit_code": output.status.code(), "signal": output.status.signal()});
            ("ok", Value::Null, None)
        }
        Err(error) => ("error", json!([]), Some(failure_kind(&error))),
    };
    let action = value.failure_action.map(|action| match action {
        FailureAction::Report => "report",
        FailureAction::Block => "block",
        FailureAction::WithholdResult => "withhold_result",
    });
    let blocked = effects
        .as_array()
        .is_some_and(|effects| effects.iter().any(|effect| effect["type"] == "block"));
    let kind = if skipped {
        "skipped"
    } else if native {
        "native"
    } else {
        "provider"
    };
    let mut record = json!({"kind": kind, "phase": "completed", "call": metadata, "status": status, "failure": failure,
        "failure_detail": failure_detail, "failure_action": action, "policy_block": if native { None } else { Some(blocked) }});
    let shadow = value.trace.as_ref().is_some_and(|trace| trace.shadow);
    if let Some(trace) = value.trace {
        record["step_trace"] = json!({
            "mode": if trace.shadow { "shadow" } else { "enforce" },
            "decision": trace.decision,
            "effect_types": trace.effect_types,
            "obligations": trace.obligations,
            "actions": trace.actions.iter().map(|action| json!({
                "kind":action.kind, "status":action.status, "call":call(&action.record)
            })).collect::<Vec<_>>(),
        });
    }
    let mut result = json!({"kind": kind, "status": status, "failure": failure,
        "failure_detail": failure_detail, "failure_action": action, "call": metadata});
    if value.best_effort {
        result["assurance"] = json!("best_effort");
        record["assurance"] = json!("best_effort");
    }
    if shadow && status == "error" {
        // Shadow failures remain available in the journal. An SDK callback
        // interprets an error status as a failed invocation even in report mode.
        result["status"] = json!("ok");
        result["failure"] = Value::Null;
        result["failure_detail"] = Value::Null;
        result["failure_action"] = Value::Null;
    }
    if native {
        result["native"] = native_output;
    } else {
        result["effects"] = effects;
    }
    (record, result)
}

pub(crate) fn preparation(error: &aw_host::Error) -> Value {
    match error {
        aw_host::Error::Preparation(value) => json!({
            "completed": value.completed.iter().map(call).collect::<Vec<_>>(),
            "failed": preparation(&value.cause),
        }),
        aw_host::Error::Call(value) => call(&value.record),
        _ => Value::Null,
    }
}

#[cfg(test)]
#[path = "audit/tool_matching.rs"]
mod tool_matching;

#[cfg(test)]
mod tests {
    use super::*;

    use std::{
        collections::BTreeMap,
        sync::Arc,
        thread,
        time::{Duration, Instant},
    };

    #[test]
    fn transport_details_preserve_deadline_cancellation_and_cleanup() {
        for (error, detail) in [
            (aw_exec::Error::DeadlineExceeded, "deadline_exceeded"),
            (aw_exec::Error::Cancelled, "cancelled"),
            (
                aw_exec::Error::Cleanup {
                    pid: 1,
                    source: std::io::Error::other("fixture"),
                },
                "cleanup",
            ),
            (
                aw_exec::Error::InputLimit {
                    limit: 1,
                    actual: 2,
                },
                "other",
            ),
        ] {
            let (record, response) = invocation(Invocation {
                best_effort: false,
                record: CallRecord {
                    config_revision: "fixture".into(),
                    binding_id: "fixture".into(),
                    provider: "fixture".into(),
                    request_id: "fixture".into(),
                    method: Method::Invoke,
                    event_id: Some("fixture".into()),
                    step_id: Some("fixture".into()),
                    elapsed: std::time::Duration::ZERO,
                    provider_execution_failed: false,
                    process: None,
                },
                result: Err(Failure::Transport(error)),
                trace: None,
                failure_action: Some(FailureAction::Report),
            });
            for value in [record, response] {
                assert_eq!(value["failure"], "transport");
                assert_eq!(value["failure_detail"], detail);
                assert_eq!(value["status"], "error");
                assert_eq!(value["failure_action"], "report");
            }
        }
    }

    #[test]
    fn shadow_failure_is_audited_and_returns_neutral_callback_effects() {
        let (record, response) = invocation(Invocation {
            best_effort: false,
            record: CallRecord {
                config_revision: "fixture".into(),
                binding_id: "fixture".into(),
                provider: "fixture".into(),
                request_id: "fixture".into(),
                method: Method::Invoke,
                event_id: Some("fixture".into()),
                step_id: Some("fixture".into()),
                elapsed: Duration::ZERO,
                provider_execution_failed: false,
                process: None,
            },
            result: Err(Failure::Transport(aw_exec::Error::DeadlineExceeded)),
            failure_action: Some(FailureAction::Report),
            trace: Some(aw_host::StepTrace {
                shadow: true,
                ..Default::default()
            }),
        });
        assert_eq!(record["status"], "error");
        assert_eq!(record["failure_detail"], "deadline_exceeded");
        assert_eq!(record["failure_action"], "report");
        assert_eq!(record["step_trace"]["mode"], "shadow");
        assert_eq!(response["status"], "ok");
        assert!(response["failure"].is_null());
        assert!(response["failure_action"].is_null());
        assert_eq!(response["effects"], json!([]));
    }

    #[test]
    fn cancellation_fences_hook_opens_blocked_in_initial_audit_claim() {
        use crate::{runtime::Runtime, Capabilities, Operation};

        let directory = tempfile::Builder::new()
            .prefix("hook-init-")
            .tempdir_in(Path::new(env!("CARGO_MANIFEST_DIR")).join("../../target"))
            .unwrap();
        let mut document = aw_config::Validator::new()
            .unwrap()
            .parse(include_bytes!("../../aw-config/examples/aw.minimal.yaml"))
            .unwrap()
            .as_value()
            .clone();
        document["spec"]["providers"]["raw"] = json!({
            "protocol":"native-hook/v1alpha1", "config":{}, "timeout_ms":1000,
            "max_output_bytes":32,
            "transport":{"type":"stdio", "location":"agent", "argv":["/bin/true"]}
        });
        document["spec"]["events"]["tool.before"]["steps"] = json!([
            {"id":"raw", "provider":"raw", "native":{}, "on_error":"report"}
        ]);
        let runtime = Runtime::new(
            serde_json::to_vec(&document).unwrap(),
            &directory.path().join("audit"),
            Arc::new(AtomicBool::new(false)),
        )
        .unwrap();
        struct Drain(Arc<Runtime>);
        impl Drop for Drain {
            fn drop(&mut self) {
                self.0.maintain(true).unwrap();
            }
        }
        let _drain = Drain(Arc::clone(&runtime));
        let call = |operation, duration| {
            runtime.handle(
                operation,
                Instant::now() + duration,
                &AtomicBool::new(false),
            )
        };
        let binding = call(
            Operation::Bind {
                target: "qoder".into(),
                capabilities: Capabilities {
                    post_permission: false,
                    failure_actions: Default::default(),
                    adapter: "qoder".into(),
                    version: "fixture".into(),
                    entrypoint: "fixture".into(),
                    events: BTreeMap::from([
                        ("tool.before".into(), vec!["observe".into(), "block".into()]),
                        ("tool.after".into(), vec!["observe".into()]),
                    ]),
                },
                cwd: directory.path().to_str().unwrap().into(),
                environment: BTreeMap::new(),
            },
            Duration::from_secs(5),
        )
        .unwrap();
        let instance = binding["instance_id"].as_str().unwrap().to_owned();
        let open = || Operation::OpenHookEvent {
            instance_id: instance.clone(),
            native_input: b"{}".to_vec(),
            event: json!({"name":"tool.before", "session_id":"session",
                "agent":{"adapter":"qoder","binding_id":"qoder","instance_id":instance},
                "tool":{"name":"tool","call_id":"call","input":{}}}),
        };
        let close = || Operation::CloseHookEvent {
            instance_id: instance.clone(),
            event: "tool.before".into(),
            session_id: "session".into(),
            call_id: "call".into(),
        };
        let (registered, closed, opened) = thread::scope(|scope| {
            let journal = runtime.audit.journal.lock().unwrap();
            let opening = scope.spawn(|| call(open(), Duration::from_secs(5)));
            let deadline = Instant::now() + Duration::from_secs(1);
            let registered = loop {
                if call(Operation::Status, Duration::from_secs(1)).unwrap()["events"] == 1 {
                    break true;
                }
                if Instant::now() >= deadline {
                    break false;
                }
                thread::sleep(Duration::from_millis(2));
            };
            let closed = call(close(), Duration::from_millis(50));
            drop(journal);
            (registered, closed, opening.join().unwrap())
        });
        let retry = call(open(), Duration::from_secs(1));
        let deadline = Instant::now() + Duration::from_secs(1);
        let drained = loop {
            if call(Operation::Status, Duration::from_secs(1)).unwrap()["events"] == 0 {
                break true;
            }
            if Instant::now() >= deadline {
                break false;
            }
            thread::sleep(Duration::from_millis(2));
        };
        assert!(registered, "did not reach in-flight initialization");
        match closed {
            Ok(value) => assert_eq!(value["closed"], true),
            Err(error) => assert!(
                matches!(error, crate::Error::Rejected(code) if code == "event_close_timeout")
            ),
        }
        assert!(
            opened.is_err(),
            "cancelled initialization published a handle"
        );
        assert!(
            matches!(retry, Err(crate::Error::Rejected(code)) if code == "native_event_closed")
        );
        assert!(drained, "cancelled initialization retained its event slot");
    }

    #[test]
    fn recent_publication_preserves_durable_order_and_latest_twenty() {
        let directory = tempfile::tempdir().unwrap();
        let audit = Audit::new(&directory.path().join("journal")).unwrap();
        let key = "a".repeat(64);
        audit.claim(&key, json!({"kind":"event"})).unwrap();
        let completion = |id| {
            json!({"phase":"completed","call":{"provider":"fixture",
            "step_id":format!("step-{id}"),"method":"invoke","elapsed_ms":1},"status":"ok"})
        };
        thread::scope(|scope| {
            let reader = audit.recent.lock().unwrap();
            let writer = scope.spawn(|| audit.append(&key, completion(0)).unwrap());
            let deadline = Instant::now() + Duration::from_secs(2);
            while !fs::read_to_string(audit.directory.join(format!("{key}.jsonl")))
                .unwrap()
                .contains("completed")
                && Instant::now() < deadline
            {
                thread::sleep(Duration::from_millis(1));
            }
            let written = fs::read_to_string(audit.directory.join(format!("{key}.jsonl")))
                .unwrap()
                .contains("completed");
            let deadline = Instant::now() + Duration::from_millis(100);
            let mut unlocked_before_publication = false;
            while Instant::now() < deadline {
                if audit.journal.try_lock().is_ok() {
                    unlocked_before_publication = true;
                    break;
                }
                thread::sleep(Duration::from_millis(1));
            }
            drop(reader);
            writer.join().unwrap();
            assert!(written);
            assert!(!unlocked_before_publication);
        });
        thread::scope(|scope| {
            for id in 1..33 {
                let audit = &audit;
                let key = &key;
                let completion = &completion;
                scope.spawn(move || audit.append(key, completion(id)).unwrap());
            }
        });
        let durable = audit.read(&key).unwrap();
        let expected: Vec<_> = durable["records"]
            .as_array()
            .unwrap()
            .iter()
            .rev()
            .take(20)
            .map(|record| record["record"]["call"]["step_id"].clone())
            .collect();
        let recent = audit.recent().unwrap();
        let actual: Vec<_> = recent["items"]
            .as_array()
            .unwrap()
            .iter()
            .map(|item| item["step_id"].clone())
            .collect();
        assert_eq!(actual, expected);
        assert!(audit.append(&"b".repeat(64), completion(99)).is_err());
        assert!(!audit.healthy());
        assert_eq!(audit.recent().unwrap(), recent);
    }
}
