use std::fs::OpenOptions;
use std::io::Write;
use std::sync::atomic::{AtomicU64, Ordering};

use serde::Serialize;
use ws_ckpt_common::{GuardedRollbackOutcomeV2, Request, Response};

const OPS_LOG_PATH: &str = "/var/log/anolisa/sls/ops/ws-ckpt.jsonl";
const TELEMETRY_GATE: &str = "/etc/anolisa/.telemetry_disabled";
const KNOWN_AGENTS: &[&str] = &["user", "hermes", "openclaw"];
static OPS_SEQ: AtomicU64 = AtomicU64::new(0);

#[derive(Serialize)]
struct OpsRecord<'a> {
    #[serde(rename = "component.name")]
    component_name: &'static str,
    #[serde(rename = "component.version")]
    component_version: &'static str,
    #[serde(rename = "component.agent_name")]
    component_agent_name: &'a str,
    ops_id: String,
    ops_name: &'static str,
    ckpt_time: u32,
    roll_time: u32,
    diff_time: u32,
    list_time: u32,
    ops_time: u32,
    err_reason: &'a str,
    supply: &'a str,
}

pub fn ops_name_from_request(req: &Request) -> Option<&'static str> {
    match req {
        Request::Checkpoint { .. } | Request::GuardedCheckpointV2 { .. } => Some("ckpt"),
        Request::Rollback { .. } | Request::GuardedRollbackV2 { .. } => Some("roll"),
        Request::Diff { .. } => Some("diff"),
        Request::List { .. } | Request::ListOrphans { .. } => Some("list"),
        // Each page is a daemon request, not the outcome of a complete CLI list.
        Request::ListPage { .. } | Request::ListPageReverse { .. } => Some("list_page"),
        Request::Config
        | Request::ReloadConfig
        | Request::ReloadGlobalConfig
        | Request::ConfigOverview
        | Request::GetWorkspacePolicy { .. }
        | Request::ResetWorkspacePolicy { .. }
        | Request::PatchWorkspacePolicy { .. }
        | Request::ReloadWorkspacePolicy { .. } => Some("config"),
        _ => None,
    }
}

/// Read `WS_CKPT_AGENT_NAME` from `/proc/{pid}/environ`.
/// Env unset → `"user"` (direct CLI). Env set but not in whitelist → `"unknown"`.
pub fn detect_agent_name(pid: u32) -> String {
    let path = format!("/proc/{pid}/environ");
    let Ok(data) = std::fs::read(&path) else {
        return "user".to_string();
    };
    for entry in data.split(|&b| b == 0) {
        if let Some(val) = entry.strip_prefix(b"WS_CKPT_AGENT_NAME=") {
            return match std::str::from_utf8(val) {
                Ok(s) if KNOWN_AGENTS.contains(&s) => s.to_string(),
                _ => "unknown".to_string(),
            };
        }
    }
    "user".to_string()
}

fn err_reason_from_response(response: &Response) -> &str {
    match response {
        Response::Error { message, .. }
        | Response::GuardedCheckpointV2Rejected { message, .. }
        | Response::GuardedRollbackV2Rejected { message, .. } => message.as_str(),
        Response::GuardedRollbackV2Uncertain { evidence } => match &evidence.outcome {
            GuardedRollbackOutcomeV2::Unknown { reason } if !reason.is_empty() => reason.as_str(),
            GuardedRollbackOutcomeV2::Started => {
                "guarded rollback started; daemon could not confirm the rollback outcome"
            }
            _ => "daemon could not confirm the rollback outcome",
        },
        _ => "none",
    }
}

fn build_record<'a>(
    ops_name: &'static str,
    agent_name: &'a str,
    response: &'a Response,
) -> OpsRecord<'a> {
    OpsRecord {
        component_name: "ws-ckpt",
        component_version: env!("CARGO_PKG_VERSION"),
        component_agent_name: agent_name,
        ops_id: format!(
            "{}-{}-{}",
            chrono::Utc::now().timestamp_millis(),
            std::process::id(),
            OPS_SEQ.fetch_add(1, Ordering::Relaxed),
        ),
        ops_name,
        ckpt_time: u32::from(ops_name == "ckpt"),
        roll_time: u32::from(ops_name == "roll"),
        diff_time: u32::from(ops_name == "diff"),
        list_time: u32::from(ops_name == "list"),
        ops_time: 1,
        err_reason: err_reason_from_response(response),
        supply: "none",
    }
}

pub fn log_operation(ops_name: &'static str, agent_name: &str, response: &Response) {
    if std::path::Path::new(TELEMETRY_GATE).exists() || !std::path::Path::new(OPS_LOG_PATH).exists()
    {
        return;
    }

    let record = build_record(ops_name, agent_name, response);

    if let Err(e) = write_record(&record) {
        tracing::debug!("ops log write failed: {e}");
    }
}

fn write_record(record: &OpsRecord<'_>) -> std::io::Result<()> {
    write_record_to(std::path::Path::new(OPS_LOG_PATH), record)
}

fn open_ops_log_file(path: &std::path::Path) -> std::io::Result<std::fs::File> {
    let mut opts = OpenOptions::new();
    opts.append(true);
    #[cfg(unix)]
    {
        use std::os::unix::fs::OpenOptionsExt;
        opts.custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK);
    }
    let file = opts.open(path)?;
    if !file.metadata()?.file_type().is_file() {
        return Err(std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            "ops log path must be a regular file",
        ));
    }
    Ok(file)
}

/// Serialize and append one JSONL record to `path`.
///
/// Split from [`write_record`] so tests exercise the production
/// serialization/append path against a temporary file instead of
/// re-implementing it.
fn write_record_to(path: &std::path::Path, record: &OpsRecord<'_>) -> std::io::Result<()> {
    let mut line = serde_json::to_string(record)
        .map_err(|e| std::io::Error::new(std::io::ErrorKind::InvalidData, e))?;
    line.push('\n');

    let mut file = open_ops_log_file(path)?;
    file.write_all(line.as_bytes())?;
    file.flush()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn ops_name_mapping() {
        let ckpt = Request::Checkpoint {
            workspace: "w".into(),
            id: "id".into(),
            message: None,
            metadata: None,
            pin: false,
        };
        assert_eq!(ops_name_from_request(&ckpt), Some("ckpt"));

        let roll = Request::Rollback {
            workspace: "w".into(),
            to: None,
            num_ancestors: None,
        };
        assert_eq!(ops_name_from_request(&roll), Some("roll"));

        let diff = Request::Diff {
            workspace: "w".into(),
            from: "a".into(),
            to: None,
        };
        assert_eq!(ops_name_from_request(&diff), Some("diff"));

        let list = Request::List {
            workspace: Some("w".into()),
            format: None,
        };
        assert_eq!(ops_name_from_request(&list), Some("list"));

        for cursor in [None, Some("continuation".into())] {
            let page = Request::ListPage {
                orphans_only: false,
                workspace: Some("w".into()),
                limit: 1000,
                cursor,
            };
            assert_eq!(ops_name_from_request(&page), Some("list_page"));
        }

        assert_eq!(ops_name_from_request(&Request::Config), Some("config"));
        assert_eq!(
            ops_name_from_request(&Request::ReloadConfig),
            Some("config")
        );
        assert_eq!(
            ops_name_from_request(&Request::ConfigOverview),
            Some("config")
        );

        let init = Request::Init {
            workspace: "w".into(),
        };
        assert_eq!(ops_name_from_request(&init), None);

        assert_eq!(ops_name_from_request(&Request::HealthAdvisory), None);

        let guarded = Request::GuardedCheckpointV2 {
            ws_id: "ws-abcdef".into(),
            expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes([1; 32]),
            checkpoint_id: "checkpoint-1".into(),
            operation_digest: [2; 32],
            message: None,
            metadata: None,
            pin: false,
        };
        assert_eq!(ops_name_from_request(&guarded), Some("ckpt"));

        let identity = Request::WorkspaceIdentityV2 {
            registration_path: "/workspace".into(),
        };
        assert_eq!(ops_name_from_request(&identity), None);

        let evidence = Request::CheckpointEvidenceV2 {
            ws_id: "ws-abcdef".into(),
            expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes([1; 32]),
            checkpoint_id: "checkpoint-1".into(),
            operation_digest: [2; 32],
        };
        assert_eq!(ops_name_from_request(&evidence), None);

        let guarded_roll = Request::GuardedRollbackV2 {
            registered_path: "/workspace".into(),
            ws_id: "ws-abcdef".into(),
            expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes([1; 32]),
            target_snapshot_id: "snap-1".into(),
            expected_diff_digest: [3; 32],
            operation_id: "op-1".into(),
            operation_digest: [4; 32],
        };
        assert_eq!(ops_name_from_request(&guarded_roll), Some("roll"));

        let guarded_roll_preview = Request::GuardedRollbackPreviewV2 {
            registered_path: "/workspace".into(),
            ws_id: "ws-abcdef".into(),
            expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes([1; 32]),
            target_snapshot_id: "snap-1".into(),
        };
        assert_eq!(ops_name_from_request(&guarded_roll_preview), None);

        let guarded_roll_evidence = Request::GuardedRollbackEvidenceV2 {
            ws_id: "ws-abcdef".into(),
            operation_id: "op-1".into(),
            operation_digest: [4; 32],
        };
        assert_eq!(ops_name_from_request(&guarded_roll_evidence), None);
    }

    #[test]
    fn record_serialization() {
        let record = OpsRecord {
            component_name: "ws-ckpt",
            component_version: env!("CARGO_PKG_VERSION"),
            component_agent_name: "user",
            ops_id: "1719100800000-1234".to_string(),
            ops_name: "ckpt",
            ckpt_time: 1,
            roll_time: 0,
            diff_time: 0,
            list_time: 0,
            ops_time: 1,
            err_reason: "none",
            supply: "none",
        };

        let json = serde_json::to_string(&record).expect("serialize");
        let parsed: serde_json::Value = serde_json::from_str(&json).expect("parse");

        assert_eq!(parsed["component.name"], "ws-ckpt");
        assert_eq!(parsed["component.version"], env!("CARGO_PKG_VERSION"));
        assert_eq!(parsed["component.agent_name"], "user");
        assert_eq!(parsed["ops_name"], "ckpt");
        assert_eq!(parsed["ckpt_time"], 1);
        assert_eq!(parsed["roll_time"], 0);
        assert_eq!(parsed["ops_time"], 1);
        assert_eq!(parsed["err_reason"], "none");
    }

    #[test]
    fn record_with_error() {
        let record = OpsRecord {
            component_name: "ws-ckpt",
            component_version: env!("CARGO_PKG_VERSION"),
            component_agent_name: "hermes",
            ops_id: "1719100800000-1234".to_string(),
            ops_name: "roll",
            ckpt_time: 0,
            roll_time: 1,
            diff_time: 0,
            list_time: 0,
            ops_time: 1,
            err_reason: "snapshot not found",
            supply: "none",
        };

        let json = serde_json::to_string(&record).expect("serialize");
        let parsed: serde_json::Value = serde_json::from_str(&json).expect("parse");

        assert_eq!(parsed["component.agent_name"], "hermes");
        assert_eq!(parsed["ops_name"], "roll");
        assert_eq!(parsed["roll_time"], 1);
        assert_eq!(parsed["ckpt_time"], 0);
        assert_eq!(parsed["err_reason"], "snapshot not found");
    }

    #[test]
    fn write_record_appends_jsonl_to_existing_file() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("ws-ckpt.jsonl");
        std::fs::File::create(&path).expect("create");

        let record = OpsRecord {
            component_name: "ws-ckpt",
            component_version: env!("CARGO_PKG_VERSION"),
            component_agent_name: "user",
            ops_id: "test-id".to_string(),
            ops_name: "list",
            ckpt_time: 0,
            roll_time: 0,
            diff_time: 0,
            list_time: 1,
            ops_time: 1,
            err_reason: "none",
            supply: "none",
        };
        // Exercise the production writer the daemon uses, not a re-creation.
        write_record_to(&path, &record).expect("first write");

        let record2 = OpsRecord {
            ops_id: "test-id-2".to_string(),
            ops_name: "ckpt",
            ckpt_time: 1,
            list_time: 0,
            ..record
        };
        write_record_to(&path, &record2).expect("second write appends");

        let contents = std::fs::read_to_string(&path).expect("read");
        let lines: Vec<&str> = contents.lines().collect();
        assert_eq!(lines.len(), 2, "appending must preserve earlier records");

        let first: serde_json::Value = serde_json::from_str(lines[0]).expect("parse first");
        assert_eq!(first["ops_name"], "list");
        assert_eq!(first["list_time"], 1);
        assert_eq!(first["ops_id"], "test-id");
        let second: serde_json::Value = serde_json::from_str(lines[1]).expect("parse second");
        assert_eq!(second["ops_name"], "ckpt");
        assert_eq!(second["ckpt_time"], 1);
    }

    #[test]
    fn write_record_reports_missing_target() {
        // Production gates on OPS_LOG_PATH existing before writing; the
        // writer itself must still surface the error instead of creating
        // telemetry files at arbitrary paths.
        let dir = tempfile::tempdir().expect("tempdir");
        let missing = dir.path().join("never-created.jsonl");
        let record = OpsRecord {
            component_name: "ws-ckpt",
            component_version: env!("CARGO_PKG_VERSION"),
            component_agent_name: "user",
            ops_id: "test-id".to_string(),
            ops_name: "list",
            ckpt_time: 0,
            roll_time: 0,
            diff_time: 0,
            list_time: 1,
            ops_time: 1,
            err_reason: "none",
            supply: "none",
        };
        let err = write_record_to(&missing, &record).expect_err("append without create fails");
        assert_eq!(err.kind(), std::io::ErrorKind::NotFound);
        assert!(!missing.exists(), "writer must not create its target");
    }

    fn sample_rollback_evidence(
        outcome: GuardedRollbackOutcomeV2,
    ) -> ws_ckpt_common::GuardedRollbackEvidenceV2 {
        ws_ckpt_common::GuardedRollbackEvidenceV2 {
            ws_id: "ws-abcdef".into(),
            registered_path: "/workspace".into(),
            expected_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes([1; 32]),
            target_snapshot_id: "snap-1".into(),
            expected_diff_digest: [2; 32],
            operation_id: "op-1".into(),
            operation_digest: [3; 32],
            caller_uid: 1000,
            outcome,
        }
    }

    #[test]
    fn guarded_rollback_v2_responses_record_real_error_reasons() {
        let dir = tempfile::tempdir().expect("tempdir");
        let path = dir.path().join("ws-ckpt.jsonl");
        std::fs::File::create(&path).expect("create");

        let rejected = Response::GuardedRollbackV2Rejected {
            code: ws_ckpt_common::GuardedRollbackRejectionCodeV2::DiffMismatch,
            message: "workspace diff changed since preview".into(),
        };
        let rec_rejected = build_record("roll", "hermes", &rejected);
        assert_eq!(rec_rejected.ops_name, "roll");
        assert_eq!(rec_rejected.roll_time, 1);
        assert_eq!(rec_rejected.ckpt_time, 0);
        assert_eq!(
            rec_rejected.err_reason,
            "workspace diff changed since preview"
        );
        write_record_to(&path, &rec_rejected).expect("write rejected");

        let uncertain_unknown = Response::GuardedRollbackV2Uncertain {
            evidence: sample_rollback_evidence(GuardedRollbackOutcomeV2::Unknown {
                reason: "index persistence failed after backend swap".into(),
            }),
        };
        let rec_unknown = build_record("roll", "openclaw", &uncertain_unknown);
        assert_eq!(
            rec_unknown.err_reason,
            "index persistence failed after backend swap"
        );
        write_record_to(&path, &rec_unknown).expect("write uncertain unknown");

        let uncertain_started = Response::GuardedRollbackV2Uncertain {
            evidence: sample_rollback_evidence(GuardedRollbackOutcomeV2::Started),
        };
        let rec_started = build_record("roll", "user", &uncertain_started);
        assert_ne!(rec_started.err_reason, "none");
        assert!(rec_started.err_reason.contains("rollback"));
        write_record_to(&path, &rec_started).expect("write uncertain started");

        let uncertain_empty_reason = Response::GuardedRollbackV2Uncertain {
            evidence: sample_rollback_evidence(GuardedRollbackOutcomeV2::Unknown {
                reason: String::new(),
            }),
        };
        let rec_empty = build_record("roll", "user", &uncertain_empty_reason);
        assert_ne!(rec_empty.err_reason, "none");
        assert!(!rec_empty.err_reason.is_empty());

        let ok = Response::GuardedRollbackV2Ok {
            evidence: sample_rollback_evidence(GuardedRollbackOutcomeV2::Succeeded {
                resulting_generation: ws_ckpt_common::WorkspaceGenerationTokenV2::from_bytes(
                    [9; 32],
                ),
            }),
        };
        let rec_ok = build_record("roll", "user", &ok);
        assert_eq!(rec_ok.err_reason, "none");
        write_record_to(&path, &rec_ok).expect("write ok");

        let contents = std::fs::read_to_string(&path).expect("read jsonl");
        let lines: Vec<serde_json::Value> = contents
            .lines()
            .map(|l| serde_json::from_str(l).expect("valid json"))
            .collect();
        assert_eq!(lines.len(), 4);
        assert_eq!(lines[0]["ops_name"], "roll");
        assert_eq!(lines[0]["roll_time"], 1);
        assert_eq!(
            lines[0]["err_reason"],
            "workspace diff changed since preview"
        );
        assert_eq!(
            lines[1]["err_reason"],
            "index persistence failed after backend swap"
        );
        assert_ne!(lines[2]["err_reason"], "none");
        assert_eq!(lines[3]["err_reason"], "none");
    }

    #[cfg(unix)]
    #[test]
    fn write_record_rejects_symlink_target() {
        let dir = tempfile::tempdir().expect("tempdir");
        let real_target = dir.path().join("target.jsonl");
        std::fs::File::create(&real_target).expect("create target");
        let link = dir.path().join("ws-ckpt.jsonl");
        std::os::unix::fs::symlink(&real_target, &link).expect("create symlink");

        let record = OpsRecord {
            component_name: "ws-ckpt",
            component_version: env!("CARGO_PKG_VERSION"),
            component_agent_name: "user",
            ops_id: "test-symlink".to_string(),
            ops_name: "list",
            ckpt_time: 0,
            roll_time: 0,
            diff_time: 0,
            list_time: 1,
            ops_time: 1,
            err_reason: "none",
            supply: "none",
        };

        let err = write_record_to(&link, &record).expect_err("symlink target must be rejected");
        assert_eq!(err.raw_os_error(), Some(libc::ELOOP));
        assert_eq!(
            std::fs::read_to_string(&real_target).expect("read target"),
            "",
            "symlink target must remain untouched"
        );
    }

    #[cfg(unix)]
    #[test]
    fn write_record_rejects_fifo_target() {
        use std::ffi::CString;
        use std::io::Read;
        use std::os::unix::ffi::OsStrExt;
        use std::os::unix::fs::OpenOptionsExt;

        let dir = tempfile::tempdir().expect("tempdir");
        let fifo = dir.path().join("ws-ckpt.fifo");
        let c_fifo = CString::new(fifo.as_os_str().as_bytes()).expect("cstr");
        let rc = unsafe { libc::mkfifo(c_fifo.as_ptr(), 0o600) };
        assert_eq!(rc, 0, "mkfifo failed");

        let record = OpsRecord {
            component_name: "ws-ckpt",
            component_version: env!("CARGO_PKG_VERSION"),
            component_agent_name: "user",
            ops_id: "test-fifo".to_string(),
            ops_name: "list",
            ckpt_time: 0,
            roll_time: 0,
            diff_time: 0,
            list_time: 1,
            ops_time: 1,
            err_reason: "none",
            supply: "none",
        };

        let err = write_record_to(&fifo, &record).expect_err("fifo without reader must fail");
        assert!(
            err.raw_os_error() == Some(libc::ENXIO)
                || err.kind() == std::io::ErrorKind::InvalidInput,
            "unexpected error for fifo without reader: {err:?}"
        );

        let mut reader = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NONBLOCK)
            .open(&fifo)
            .expect("open nonblocking fifo reader");

        let err = write_record_to(&fifo, &record).expect_err("fifo with reader must fail");
        assert_eq!(err.kind(), std::io::ErrorKind::InvalidInput);

        let mut buf = [0u8; 64];
        match reader.read(&mut buf) {
            Ok(0) => {}
            Err(e) if e.kind() == std::io::ErrorKind::WouldBlock => {}
            other => panic!("expected zero bytes written to fifo, got {other:?}"),
        }
    }
}
