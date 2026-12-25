//! Deterministic retention planning and lock-safe orphan recovery.

use std::collections::BTreeSet;

#[cfg(test)]
mod blocked_tests;
mod lifecycle;
use std::fs::{File, OpenOptions};
use std::io::{Read, Seek, SeekFrom};
use std::path::{Path, PathBuf};

use chrono::{DateTime, Duration, Utc};
use cosh_types::audit::{
    AuditActor, AuditActorKind, AuditComponent, AuditComponentName, AuditControlData,
    AuditEventOutcome, AuditEventType, AuditEventV1, AuditIdentity, AuditOutcomeStatus,
    AuditRedaction, AuditRedactionStatus, AuditSettings, AuditSubject, KnownAuditEventType,
};
use cosh_types::error::{CoshError, ErrorCode};
use nix::fcntl::{Flock, FlockArg};
use serde::Serialize;

#[cfg(unix)]
use std::os::unix::fs::OpenOptionsExt;

use super::state::{read_state, update_state, AuditOperationalState, AuditStateError};
use super::store::{close_without_replace, ensure_private_dir, validate_private_file};
use super::store::{AuditDurability, AuditSegmentWriter};

/// Stable reason a closed segment is selected for deletion.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RetentionReason {
    /// Segment modification time is older than the configured age limit.
    Age,
    /// Oldest-first deletion is required to meet the disk cap.
    DiskCap,
}

/// One deterministic closed-segment retention candidate.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct RetentionCandidate {
    /// Safe segment basename.
    pub basename: String,
    /// Segment size in bytes.
    pub bytes: u64,
    /// Filesystem observation time used for ordering.
    pub timestamp: DateTime<Utc>,
    /// Selection reason.
    pub reason: RetentionReason,
}

/// Deterministic retention plan shared by dry-run and execution.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct RetentionPlan {
    /// Total bytes across discovered active and closed segments.
    pub total_bytes: u64,
    /// Bytes selected for removal.
    pub selected_bytes: u64,
    /// Ordered closed-segment candidates.
    pub candidates: Vec<RetentionCandidate>,
    /// Whether discovery stopped at a fixed safety limit.
    pub truncated: bool,
}

/// Result of one crash-orphan recovery attempt.
#[derive(Debug, Clone, PartialEq, Eq, Serialize)]
pub struct OrphanRecovery {
    /// Safe recovered segment basename.
    pub basename: String,
    /// Whether the recovered segment ended in a partial record.
    pub trailing_partial_record: bool,
}

/// Result of an executed retention pass.
#[derive(Debug, Clone, Default, PartialEq, Eq, Serialize)]
pub struct RetentionExecution {
    /// Completion status of the coordinated pass.
    pub status: RetentionExecutionStatus,
    /// Plan computed immediately before deletion.
    pub plan: RetentionPlan,
    /// Successfully deleted segment basenames.
    pub deleted: Vec<String>,
    /// Safe basenames that could not be deleted.
    pub failed: Vec<String>,
    /// Crash-orphan segments recovered before planning.
    pub recovered: Vec<OrphanRecovery>,
}

/// Outcome of one coordinated retention execution.
#[derive(Debug, Clone, Copy, Default, PartialEq, Eq, Serialize)]
#[serde(rename_all = "snake_case")]
pub enum RetentionExecutionStatus {
    /// Another live process owns the retention lock.
    SkippedBusy,
    /// Every selected deletion and audit event completed.
    #[default]
    Complete,
    /// At least one selected deletion failed.
    Partial,
    /// Lifecycle evidence could not be inspected safely within the fixed limits.
    Blocked,
}

/// Starts a best-effort retention pass when the last successful pass is older than 24 hours.
///
/// The returned thread is intentionally detached by long-lived callers. Coordination remains
/// bounded by `retention.lock`, so concurrent Core processes cannot delete the same segment.
// Keep the explicit predicates aligned with the query filter implementation.
#[allow(clippy::unnecessary_map_or)]
pub fn schedule_retention(root: PathBuf, settings: AuditSettings, component: AuditComponentName) {
    let now = Utc::now();
    let due = read_state(&root)
        .ok()
        .flatten()
        .and_then(|state| state.last_retention_success)
        .map_or(true, |last| {
            now.signed_duration_since(last) >= Duration::hours(24)
        });
    if !due {
        return;
    }
    std::thread::spawn(move || {
        run_retention_pass(&root, settings, component);
    });
}

/// Executes one scheduled pass and persists its health state.
///
/// Split out of the detached worker so tests can drive the exact
/// production path — including the logged persist failure — without
/// spawning or joining a thread.
fn run_retention_pass(root: &Path, settings: AuditSettings, component: AuditComponentName) {
    let result = execute_retention(root, &settings, Utc::now());
    let mut state = read_state(root)
        .ok()
        .flatten()
        .unwrap_or_else(|| AuditOperationalState::new(settings.clone()));
    match result {
        Ok(execution) => {
            if execution.status == RetentionExecutionStatus::SkippedBusy {
                return;
            }
            let event_result = emit_retention_event(root, component, &execution, &settings);
            if let Err(error) = &event_result {
                tracing::warn!(target: "cosh_audit", ?error, "scheduled retention event write failed");
            }
            if execution.status == RetentionExecutionStatus::Complete && event_result.is_ok() {
                state.last_retention_success = Some(Utc::now());
                state.last_retention_error = None;
            } else {
                state.last_retention_error = Some(AuditStateError {
                    operation: "retention".to_string(),
                    code: if event_result.is_err() {
                        "event_write_failed".to_string()
                    } else if execution.status == RetentionExecutionStatus::Blocked {
                        "lifecycle_scan_blocked".to_string()
                    } else {
                        "partial_delete".to_string()
                    },
                    occurred_at: Utc::now(),
                });
            }
        }
        Err(error) => {
            state.last_retention_error = Some(AuditStateError {
                operation: "retention".to_string(),
                code: format!("{:?}", error.code).to_ascii_lowercase(),
                occurred_at: Utc::now(),
            });
        }
    }
    // A failed persist leaves the health diagnostics showing stale
    // retention state — an old error that was actually cleared, or a
    // missing one — so surface it instead of dropping it silently.
    if let Err(error) = update_state(root, settings, |current| {
        current.last_retention_error = state.last_retention_error;
        current.last_retention_success = state.last_retention_success;
    }) {
        tracing::warn!(
            target: "cosh_audit",
            "failed to persist retention health state: {error}"
        );
    }
}

fn emit_retention_event(
    root: &Path,
    component: AuditComponentName,
    execution: &RetentionExecution,
    settings: &AuditSettings,
) -> Result<(), CoshError> {
    let mut writer =
        AuditSegmentWriter::create_with_settings(root, component.clone(), settings.clone())?;
    let now = Utc::now();
    let payload = AuditControlData {
        operation: Some("scheduled_retention".to_string()),
        count: Some(execution.deleted.len() as u64),
        bytes: Some(
            execution
                .plan
                .candidates
                .iter()
                .filter(|candidate| execution.deleted.contains(&candidate.basename))
                .map(|candidate| candidate.bytes)
                .sum(),
        ),
        ..AuditControlData::default()
    };
    let mut event = AuditEventV1::new(
        uuid::Uuid::new_v4().to_string(),
        AuditEventType::from(KnownAuditEventType::RetentionPruned),
        now,
        now,
        0,
        AuditComponent {
            name: component,
            version: env!("CARGO_PKG_VERSION").to_string(),
        },
        AuditIdentity::default(),
        AuditActor {
            kind: AuditActorKind::System,
            uid: None,
            euid: None,
        },
        AuditEventOutcome {
            status: if execution.status == RetentionExecutionStatus::Complete {
                AuditOutcomeStatus::Success
            } else {
                AuditOutcomeStatus::Failed
            },
            code: None,
            retryable: execution.status != RetentionExecutionStatus::Complete,
        },
        AuditSubject {
            kind: "retention".to_string(),
            name: None,
        },
        &payload,
        AuditRedaction {
            policy_version: "audit-redaction-v1".to_string(),
            status: AuditRedactionStatus::Clean,
            fields: Vec::new(),
        },
    )
    .map_err(|error| retention_error(format!("build retention event: {error}")))?;
    writer.append(&mut event, AuditDurability::SecurityBoundary)?;
    writer.close()
}

#[derive(Debug, Clone)]
struct SegmentInfo {
    path: PathBuf,
    basename: String,
    bytes: u64,
    timestamp: DateTime<Utc>,
    active: bool,
}

/// Plans age-first then oldest-first disk-cap retention without mutation.
///
/// # Errors
///
/// Returns a safe audit error when the segment tree cannot be inspected or
/// `retention_days` exceeds the supported timestamp range.
pub fn plan_retention(
    root: &Path,
    settings: &AuditSettings,
    now: DateTime<Utc>,
) -> Result<RetentionPlan, CoshError> {
    let cutoff = retention_cutoff(now, settings)?;
    let (segments, truncated) = discover_segments(root)?;
    let (plan, protection) = build_retention_plan(segments, truncated, cutoff, settings);
    protection.ok_or_else(|| retention_error("lifecycle_scan_blocked"))?;
    Ok(plan)
}

/// Plans retention without mutating recoverable orphan segments.
///
/// Unlocked active files are modeled as the closed files that execution would
/// produce, while live locked writers remain active and ineligible.
///
/// # Errors
///
/// Returns a safe audit error when the segment tree cannot be inspected or
/// `retention_days` exceeds the supported timestamp range.
pub fn plan_retention_dry_run(
    root: &Path,
    settings: &AuditSettings,
    now: DateTime<Utc>,
) -> Result<RetentionPlan, CoshError> {
    let cutoff = retention_cutoff(now, settings)?;
    let (mut segments, truncated) = discover_segments(root)?;
    let mut orphan_locks = Vec::new();
    for segment in segments.iter_mut().filter(|segment| segment.active) {
        let Ok(file) = open_existing_private(&segment.path) else {
            continue;
        };
        let Ok(lock) = Flock::lock(file, FlockArg::LockExclusiveNonblock) else {
            continue;
        };
        segment.active = false;
        segment.basename = segment.basename.trim_end_matches(".active").to_string();
        orphan_locks.push(lock);
    }
    drop(orphan_locks);
    let (plan, protection) = build_retention_plan(segments, truncated, cutoff, settings);
    protection.ok_or_else(|| retention_error("lifecycle_scan_blocked"))?;
    Ok(plan)
}

/// Latest segment timestamp that age-based retention still selects.
///
/// The subtraction saturates `DateTime` before `retention_days` saturates
/// `u32`, so a value the config layer accepts can still be unrepresentable.
/// Reject it instead of panicking: an age limit that reaches past the
/// timestamp range is a configuration error, not an empty selection.
fn retention_cutoff(
    now: DateTime<Utc>,
    settings: &AuditSettings,
) -> Result<DateTime<Utc>, CoshError> {
    now.checked_sub_signed(Duration::days(i64::from(settings.retention_days)))
        .ok_or_else(|| {
            CoshError::new(
                ErrorCode::InvalidInput,
                "retention_days is outside the supported timestamp range",
                "audit",
            )
            .with_hint("lower retention_days in the existing [audit] table")
        })
}

fn build_retention_plan(
    mut segments: Vec<SegmentInfo>,
    truncated: bool,
    cutoff: DateTime<Utc>,
    settings: &AuditSettings,
) -> (RetentionPlan, Option<lifecycle::Protection>) {
    segments.sort_by(|left, right| {
        left.timestamp
            .cmp(&right.timestamp)
            .then_with(|| left.basename.cmp(&right.basename))
    });
    let total_bytes = segments
        .iter()
        .fold(0_u64, |total, segment| total.saturating_add(segment.bytes));
    let protection = lifecycle::Protection::read(&segments, truncated);
    let order = protection
        .as_ref()
        .map(|guard| guard.order(&segments))
        .unwrap_or_default();
    let mut candidates = Vec::new();
    let mut selected = BTreeSet::new();
    let mut selected_bytes = 0_u64;
    for index in &order {
        let segment = &segments[*index];
        if segment.timestamp < cutoff && protection.as_ref().unwrap().ready(*index, &selected) {
            selected.insert(*index);
            selected_bytes = selected_bytes.saturating_add(segment.bytes);
            candidates.push(RetentionCandidate {
                basename: segment.basename.clone(),
                bytes: segment.bytes,
                timestamp: segment.timestamp,
                reason: RetentionReason::Age,
            });
        }
    }
    let mut remaining = total_bytes.saturating_sub(selected_bytes);
    for index in order {
        if remaining <= settings.max_disk_bytes {
            break;
        }
        if selected.contains(&index) || !protection.as_ref().unwrap().ready(index, &selected) {
            continue;
        }
        let segment = &segments[index];
        selected.insert(index);
        selected_bytes = selected_bytes.saturating_add(segment.bytes);
        remaining = remaining.saturating_sub(segment.bytes);
        candidates.push(RetentionCandidate {
            basename: segment.basename.clone(),
            bytes: segment.bytes,
            timestamp: segment.timestamp,
            reason: RetentionReason::DiskCap,
        });
    }
    (
        RetentionPlan {
            total_bytes,
            selected_bytes,
            candidates,
            truncated,
        },
        protection,
    )
}

/// Recovers only active segments whose advisory lock can be acquired.
///
/// # Errors
///
/// Returns an error when the segment tree cannot be inspected safely. Locked
/// live segments are skipped and are not errors.
pub fn recover_orphans(root: &Path) -> Result<Vec<OrphanRecovery>, CoshError> {
    let (segments, _) = discover_segments(root)?;
    let mut recovered = Vec::new();
    for segment in segments.into_iter().filter(|segment| segment.active) {
        let file = match open_existing_private(&segment.path) {
            Ok(file) => file,
            Err(_) => continue,
        };
        let mut locked = match Flock::lock(file, FlockArg::LockExclusiveNonblock) {
            Ok(locked) => locked,
            Err(_) => continue,
        };
        let trailing_partial_record = has_partial_tail(&mut locked).unwrap_or(true);
        let closed = segment
            .path
            .with_file_name(segment.basename.trim_end_matches(".active"));
        close_without_replace(&segment.path, &closed)
            .map_err(|error| retention_io_error("recover orphan", &segment.path, error))?;
        recovered.push(OrphanRecovery {
            basename: closed
                .file_name()
                .and_then(|name| name.to_str())
                .unwrap_or("<invalid-basename>")
                .to_string(),
            trailing_partial_record,
        });
    }
    recovered.sort_by(|left, right| left.basename.cmp(&right.basename));
    Ok(recovered)
}

/// Executes one bounded retention pass under `retention.lock`.
///
/// # Errors
///
/// Returns a stable error when lock setup, safe discovery, or the configured
/// age limit cannot proceed. An unrepresentable `retention_days` fails before
/// the lock is taken or any orphan segment is recovered.
/// A busy lock returns an execution with no mutation.
pub fn execute_retention(
    root: &Path,
    settings: &AuditSettings,
    now: DateTime<Utc>,
) -> Result<RetentionExecution, CoshError> {
    let cutoff = retention_cutoff(now, settings)?;
    ensure_private_dir(root)?;
    ensure_private_dir(&root.join("v1"))?;
    let Some(_lock) = try_retention_lock(root)? else {
        return Ok(RetentionExecution {
            status: RetentionExecutionStatus::SkippedBusy,
            ..RetentionExecution::default()
        });
    };
    let recovered = recover_orphans(root)?;
    let (mut segments, truncated) = discover_segments(root)?;
    segments.sort_by(|left, right| {
        left.timestamp
            .cmp(&right.timestamp)
            .then_with(|| left.basename.cmp(&right.basename))
    });
    let (plan, protection) = build_retention_plan(segments.clone(), truncated, cutoff, settings);
    let mut removed = BTreeSet::new();
    let mut deleted = Vec::new();
    let mut failed = Vec::new();
    for candidate in &plan.candidates {
        let Some(segment) = segments
            .iter()
            .find(|segment| !segment.active && segment.basename == candidate.basename)
        else {
            failed.push(candidate.basename.clone());
            continue;
        };
        let index = segments
            .iter()
            .position(|current| current.path == segment.path)
            .unwrap();
        if !protection
            .as_ref()
            .is_some_and(|guard| guard.can_remove(index, &segments, &removed))
        {
            failed.push(candidate.basename.clone());
            continue;
        }
        match std::fs::remove_file(&segment.path) {
            Ok(()) => {
                removed.insert(index);
                deleted.push(candidate.basename.clone());
            }
            Err(_) => failed.push(candidate.basename.clone()),
        }
    }
    Ok(RetentionExecution {
        status: if protection.is_none() {
            RetentionExecutionStatus::Blocked
        } else if failed.is_empty() {
            RetentionExecutionStatus::Complete
        } else {
            RetentionExecutionStatus::Partial
        },
        plan,
        deleted,
        failed,
        recovered,
    })
}

fn try_retention_lock(root: &Path) -> Result<Option<Flock<File>>, CoshError> {
    let path = root.join("v1/retention.lock");
    let mut options = OpenOptions::new();
    options.read(true).write(true).create(true);
    #[cfg(unix)]
    options.mode(0o600).custom_flags(nix::libc::O_NOFOLLOW);
    let file = options
        .open(&path)
        .map_err(|error| retention_io_error("open retention lock", &path, error))?;
    validate_private_file(&file, &path)?;
    match Flock::lock(file, FlockArg::LockExclusiveNonblock) {
        Ok(lock) => Ok(Some(lock)),
        Err(_) => Ok(None),
    }
}

fn discover_segments(root: &Path) -> Result<(Vec<SegmentInfo>, bool), CoshError> {
    const LIMIT: usize = 4096;
    let directory = root.join("v1/segments");
    let dates = match std::fs::read_dir(&directory) {
        Ok(dates) => dates,
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            return Ok((Vec::new(), false));
        }
        Err(error) => return Err(discovery_io_error("read segments", &directory, error)),
    };
    let mut paths = BTreeSet::new();
    let mut truncated = false;
    for date in dates {
        let date =
            date.map_err(|error| discovery_io_error("read segment date", &directory, error))?;
        let kind = date
            .file_type()
            .map_err(|error| discovery_io_error("inspect segment date", &date.path(), error))?;
        if !kind.is_dir() {
            continue;
        }
        let date_path = date.path();
        let entries = std::fs::read_dir(&date_path)
            .map_err(|error| discovery_io_error("read segment date", &date_path, error))?;
        for entry in entries {
            let entry = entry
                .map_err(|error| discovery_io_error("read segment entry", &date_path, error))?;
            let kind = entry.file_type().map_err(|error| {
                discovery_io_error("inspect segment entry", &entry.path(), error)
            })?;
            if !kind.is_file() {
                continue;
            }
            let basename = entry.file_name().to_string_lossy().into_owned();
            let active = basename.ends_with(".jsonl.active");
            if !active && !basename.ends_with(".jsonl") {
                continue;
            }
            paths.insert(entry.path());
            if paths.len() > LIMIT {
                paths.pop_last();
                truncated = true;
            }
        }
    }
    let mut segments = Vec::with_capacity(paths.len());
    for path in paths {
        let basename = path
            .file_name()
            .map(|name| name.to_string_lossy().into_owned())
            .unwrap_or_default();
        let active = basename.ends_with(".jsonl.active");
        let metadata = std::fs::symlink_metadata(&path)
            .map_err(|error| discovery_io_error("inspect segment", &path, error))?;
        if !metadata.file_type().is_file() {
            continue;
        }
        let timestamp = metadata
            .modified()
            .map(DateTime::<Utc>::from)
            .map_err(|error| discovery_io_error("read segment timestamp", &path, error))?;
        segments.push(SegmentInfo {
            path,
            basename,
            bytes: metadata.len(),
            timestamp,
            active,
        });
    }
    Ok((segments, truncated))
}

fn open_existing_private(path: &Path) -> Result<File, CoshError> {
    let mut options = OpenOptions::new();
    options.read(true).write(true);
    #[cfg(unix)]
    options.custom_flags(nix::libc::O_NOFOLLOW | nix::libc::O_NONBLOCK);
    let file = options
        .open(path)
        .map_err(|error| retention_io_error("open active segment", path, error))?;
    validate_private_file(&file, path)?;
    Ok(file)
}

fn has_partial_tail(file: &mut File) -> std::io::Result<bool> {
    let length = file.metadata()?.len();
    if length == 0 {
        return Ok(false);
    }
    file.seek(SeekFrom::End(-1))?;
    let mut byte = [0_u8; 1];
    file.read_exact(&mut byte)?;
    Ok(byte[0] != b'\n')
}

fn discovery_io_error(operation: &str, path: &Path, error: std::io::Error) -> CoshError {
    retention_error(retention_io_error(operation, path, error).message)
}

fn retention_io_error(operation: &str, path: &Path, error: std::io::Error) -> CoshError {
    let basename = path
        .file_name()
        .and_then(|name| name.to_str())
        .unwrap_or("<invalid-basename>");
    CoshError::new(
        ErrorCode::AuditUnavailable,
        format!("{operation} {basename}: {error}"),
        "audit",
    )
}

fn retention_error(message: impl Into<String>) -> CoshError {
    CoshError::new(ErrorCode::AuditLogError, message, "audit")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(unix)]
    #[test]
    fn scheduled_event_succeeds_without_writer_contention() {
        let root = private_root();
        emit_retention_event(
            root.path(),
            AuditComponentName::CoshCore,
            &RetentionExecution::default(),
            &AuditSettings::default(),
        )
        .unwrap();
    }

    #[cfg(unix)]
    #[test]
    fn scheduled_retention_records_success_after_persisting_event() {
        let root = private_root();
        schedule_retention(
            root.path().to_path_buf(),
            AuditSettings::default(),
            AuditComponentName::CoshCore,
        );
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let state = loop {
            if let Some(state) = read_state(root.path()).unwrap() {
                if state.last_retention_success.is_some() {
                    break state;
                }
                assert!(state.last_retention_error.is_none(), "{state:?}");
            }
            assert!(
                std::time::Instant::now() < deadline,
                "scheduler did not finish"
            );
            std::thread::yield_now();
        };
        assert!(state.last_retention_error.is_none());
        let (segments, _) = discover_segments(root.path()).unwrap();
        assert_eq!(segments.len(), 1);
        assert!(!segments[0].active);
        let event: AuditEventV1 =
            serde_json::from_slice(&std::fs::read(&segments[0].path).unwrap()).unwrap();
        assert_eq!(event.event_type.as_str(), "retention.pruned");
        assert_eq!(event.data()["operation"], "scheduled_retention");
        assert_eq!(event.outcome.status, AuditOutcomeStatus::Success);
    }

    #[cfg(unix)]
    #[test]
    fn run_retention_pass_warns_when_persist_fails() {
        use std::os::unix::fs::PermissionsExt;

        let root = private_root();
        // The owner keeps read access, so the v1 tree still passes the
        // private-directory checks, but every state publish inside it now
        // fails: exactly the persist failure the warn branch witnesses.
        std::fs::set_permissions(
            root.path().join("v1"),
            std::fs::Permissions::from_mode(0o500),
        )
        .unwrap();
        crate::audit::capture_logs(|logs| {
            run_retention_pass(
                root.path(),
                AuditSettings::default(),
                AuditComponentName::CoshCore,
            );
            let output = String::from_utf8(logs.lock().unwrap().clone()).unwrap();
            assert!(output.contains("cosh_audit"), "log output: {output}");
            assert!(
                output.contains("failed to persist retention health state"),
                "log output: {output}"
            );
        });
        assert!(!root.path().join("v1/state.json").exists());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn scheduled_event_serializes_with_startup_writer_admission() {
        let root = private_root();
        let mut startup =
            AuditSegmentWriter::create(root.path(), AuditComponentName::CoshCore).unwrap();
        emit_retention_event(
            root.path(),
            AuditComponentName::CoshCore,
            &RetentionExecution::default(),
            &AuditSettings::default(),
        )
        .unwrap();
        let (segments, _) = discover_segments(root.path()).unwrap();
        let bytes = std::fs::read(&segments[0].path).unwrap();
        let mut event: AuditEventV1 = serde_json::from_slice(&bytes).unwrap();
        startup
            .append(&mut event, AuditDurability::Ordinary)
            .unwrap();
        let file = OpenOptions::new()
            .read(true)
            .write(true)
            .open(root.path().join("v1/write-budget.lock"))
            .unwrap();
        let serialization = super::super::store::serialize_writes().unwrap();
        let reservation = Flock::lock(file, FlockArg::LockExclusive).unwrap();
        let path = root.path().to_path_buf();
        let (started_tx, started_rx) = std::sync::mpsc::channel();
        let (done_tx, done_rx) = std::sync::mpsc::channel();
        let worker = std::thread::spawn(move || {
            started_tx.send(nix::unistd::gettid()).unwrap();
            let result = emit_retention_event(
                &path,
                AuditComponentName::CoshCore,
                &RetentionExecution::default(),
                &AuditSettings::default(),
            );
            done_tx.send(result).unwrap();
        });
        let tid = started_rx.recv().unwrap();
        let deadline = std::time::Instant::now() + std::time::Duration::from_secs(5);
        let mut waited = false;
        let early = loop {
            if let Ok(result) = done_rx.try_recv() {
                break Some(result);
            }
            let syscall = std::fs::read_to_string(format!("/proc/self/task/{tid}/syscall"))
                .unwrap_or_default();
            let mut fields = syscall.split_whitespace();
            let number = fields.next().and_then(|n| n.parse::<i64>().ok());
            let operation = fields
                .nth(1)
                .and_then(|n| i64::from_str_radix(n.trim_start_matches("0x"), 16).ok());
            if number == Some(nix::libc::SYS_futex)
                && operation.is_some_and(|op| matches!(op & 127, 0 | 9))
            {
                waited = true;
                break None;
            }
            if std::time::Instant::now() >= deadline {
                break None;
            }
            std::thread::yield_now();
        };
        drop(reservation);
        drop(serialization);
        let result = match early {
            Some(result) => result,
            None => done_rx.recv().unwrap(),
        };
        worker.join().unwrap();
        assert!(result.is_ok(), "real retention emitter error: {result:?}");
        assert!(waited, "scheduled event did not wait for writer admission");
        startup.close().unwrap();
    }

    #[cfg(unix)]
    fn private_root() -> crate::audit::AuditTestDir {
        let root = crate::audit::AuditTestDir::create();
        ensure_private_dir(&root.path().join("v1")).unwrap();
        ensure_private_dir(&root.path().join("v1/segments")).unwrap();
        root
    }

    #[cfg(unix)]
    #[test]
    fn planner_selects_age_before_disk_cap_and_never_active() {
        let root = private_root();
        let date = root.path().join("v1/segments/2020-01-01");
        ensure_private_dir(&date).unwrap();
        std::fs::write(date.join("old.jsonl"), vec![b'\n'; 10]).unwrap();
        std::fs::write(date.join("live.jsonl.active"), vec![b'\n'; 100]).unwrap();
        #[cfg(unix)]
        for path in [date.join("old.jsonl"), date.join("live.jsonl.active")] {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(path, std::fs::Permissions::from_mode(0o600)).unwrap();
        }
        let settings = AuditSettings {
            retention_days: 1,
            max_disk_bytes: 1,
            ..AuditSettings::default()
        };
        let plan = plan_retention(root.path(), &settings, Utc::now() + Duration::days(2)).unwrap();
        assert_eq!(plan.candidates.len(), 1);
        assert_eq!(plan.candidates[0].basename, "old.jsonl");
        assert_eq!(plan.candidates[0].reason, RetentionReason::Age);
    }

    #[cfg(unix)]
    fn aged_root(retention_days: u32) -> (crate::audit::AuditTestDir, AuditSettings) {
        let root = private_root();
        let date = root.path().join("v1/segments/2020-01-01");
        ensure_private_dir(&date).unwrap();
        std::fs::write(date.join("old.jsonl"), vec![b'\n'; 10]).unwrap();
        {
            use std::os::unix::fs::PermissionsExt;
            std::fs::set_permissions(
                date.join("old.jsonl"),
                std::fs::Permissions::from_mode(0o600),
            )
            .unwrap();
        }
        let settings = AuditSettings {
            retention_days,
            ..AuditSettings::default()
        };
        (root, settings)
    }

    #[cfg(unix)]
    #[test]
    fn unrepresentable_retention_days_is_a_stable_error() {
        let (root, settings) = aged_root(u32::MAX);
        for error in [
            plan_retention(root.path(), &settings, Utc::now()).unwrap_err(),
            plan_retention_dry_run(root.path(), &settings, Utc::now()).unwrap_err(),
            execute_retention(root.path(), &settings, Utc::now()).unwrap_err(),
        ] {
            assert_eq!(error.code, ErrorCode::InvalidInput);
            assert_eq!(
                error.message,
                "retention_days is outside the supported timestamp range"
            );
        }
        // The age limit is rejected before the lock or any recovery mutates
        // the tree.
        assert!(!root.path().join("v1/retention.lock").exists());
        assert!(root
            .path()
            .join("v1/segments/2020-01-01/old.jsonl")
            .exists());
    }

    #[cfg(unix)]
    #[test]
    fn representable_large_retention_days_plans_without_age_candidates() {
        let (root, settings) = aged_root(100_000);
        let plan = plan_retention(root.path(), &settings, Utc::now()).unwrap();
        assert!(plan.candidates.is_empty());
        assert_eq!(plan.total_bytes, 10);
    }
}
