//! The migration run journal.
//!
//! Every `apply` writes this append-only event log; `verify` and `rollback`
//! read it. The journal is a sidecar of the destination database (never a
//! table inside it) so the store's schema contract stays exactly what the
//! daemon and v1 converge to. It is created `0600` in the destination's `0700`
//! directory.
//!
//! A `begin` line is durable before the first insert, each committed batch
//! adds a `security_batch` / `observability_batch` line that is fsynced
//! **while the destination transaction is still open**, and a final `end`
//! line closes the run. Those lines are *prepare* evidence: the authority for
//! ownership is the provenance table the same transaction writes into the
//! destination, so rows are owned only if the commit that inserted them
//! succeeded. A rolled-back transaction leaves provenance for no row, and a
//! crashed run's committed batches stay owned by it. Rollback marks runs with
//! further append-only `rollback` lines instead of rewriting the file, so no
//! crash can truncate unrelated evidence.
//!
//! Journals written before transaction-bound provenance existed have no
//! `transactional` marker and only id lists. Their ownership cannot be proven,
//! so `verify` reports them as unverified and `rollback` refuses to delete
//! rows from them.
//!
//! All mutating commands serialize on an exclusive `flock` of the journal
//! (see [`RunJournal`] and [`JournalLock`]); the lock is released when the
//! handle drops. A writer repairs a torn final append under that lock before
//! adding its own lines or deleting destination rows.

use std::collections::HashMap;
use std::fs;
use std::io::{Read as _, Seek as _, Write as _};
use std::os::unix::fs::PermissionsExt;
use std::path::{Path, PathBuf};

use rustix::fs::{FlockOperation, Mode, OFlags};
use serde::{Deserialize, Serialize};

use crate::source::{FileIdentity, ObservabilitySourceRow};

/// Message a contender sees when another migration operation holds the lock.
const LOCKED: &str = "another migration operation is running";

/// A security-event row this run proved it inserted.
///
/// Deletion and verification bind on the verified owner as well as the id, so
/// a pre-existing row that merely shares the `event_id` is never adopted.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
pub struct EventInsert {
    /// Event id the destination accepted.
    pub event_id: String,
    /// Verified owner the row carries.
    pub owner_uid: u32,
}

/// An observability row this run proved it inserted.
///
/// The v1 stream has no stable identifier and the destination's `id` is a
/// plain rowid alias, so a pruned-and-reused id can later point at unrelated
/// content. Every field the row was inserted with is recorded here and used
/// to bind verification and deletion to the exact row (#6605 phase 5).
#[derive(Debug, Clone, PartialEq, Serialize, Deserialize)]
pub struct ObservabilityInsert {
    /// Destination row id at insert time.
    pub id: i64,
    /// Verified owner the row carries.
    pub owner_uid: u32,
    /// Hook name as stored.
    pub hook: String,
    /// Wire-format observation timestamp.
    pub observed_at: String,
    /// Observation timestamp as epoch seconds, exactly as inserted.
    ///
    /// Absent (0.0) in journals written before it was recorded; those runs
    /// are never trusted for ownership (see [`RunRecord::transactional`]).
    #[serde(default)]
    pub observed_at_epoch: f64,
    /// Session correlation.
    pub session_id: String,
    /// Run correlation.
    pub run_id: String,
    /// Serialized metrics object, exactly as inserted.
    pub metrics_json: String,
    /// Serialized metadata object, exactly as inserted.
    pub metadata_json: String,
    /// Optional LLM call correlation.
    pub call_id: Option<String>,
    /// Optional tool call correlation.
    pub tool_call_id: Option<String>,
}

impl ObservabilityInsert {
    /// Captures the evidence of one inserted observability row.
    #[must_use]
    pub(crate) fn of(owner_uid: u32, id: i64, row: &ObservabilitySourceRow) -> Self {
        Self {
            id,
            owner_uid,
            hook: row.hook.clone(),
            observed_at: row.observed_at.clone(),
            observed_at_epoch: row.observed_at_epoch,
            session_id: row.session_id.clone(),
            run_id: row.run_id.clone(),
            metrics_json: row.metrics_json.clone(),
            metadata_json: row.metadata_json.clone(),
            call_id: row.call_id.clone(),
            tool_call_id: row.tool_call_id.clone(),
        }
    }
}

/// One `apply` run, assembled from its journal lines.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunRecord {
    /// Unique run identifier.
    pub run_id: String,
    /// When the run started, UTC ISO-8601.
    pub started_at: String,
    /// When the run finished, UTC ISO-8601; empty for an incomplete run.
    pub finished_at: String,
    /// Destination database the run wrote to.
    pub destination: String,
    /// Retention cutoff the run applied, in days (`None` = no cutoff).
    pub retention_days: Option<u32>,
    /// Per-source evidence and counters.
    pub sources: Vec<RunSource>,
    /// Totals across sources.
    pub totals: RunTotals,
    /// Security-event ids this run imported, in the pre-provenance format of
    /// journals written before batch evidence existed.
    #[serde(default)]
    pub imported_event_ids: Vec<String>,
    /// Security-event rows this run proved it inserted.
    #[serde(default)]
    pub event_inserts: Vec<EventInsert>,
    /// Observability destination row ids this run imported, in the
    /// pre-provenance format of journals written before batch evidence
    /// existed.
    #[serde(default)]
    pub imported_observability_rowids: Vec<i64>,
    /// Observability rows this run proved it inserted.
    #[serde(default)]
    pub observability_inserts: Vec<ObservabilityInsert>,
    /// Whether the run has been rolled back.
    #[serde(default)]
    pub rolled_back: bool,
    /// When the run was rolled back, if it was.
    #[serde(default)]
    pub rolled_back_at: Option<String>,
    /// Whether the run reached its `end` line. A `false` record is an
    /// interrupted run whose committed batches are still owned by it.
    #[serde(default = "default_true")]
    pub complete: bool,
    /// Whether ownership is transaction-bound in the destination database.
    ///
    /// `true` means the destination carries a provenance row for every insert
    /// the run committed, written in the same transaction as the row itself.
    /// `false` marks a journal written before that existed; its id lists are
    /// not proof that the run inserted anything, so it must not drive
    /// destructive rollback.
    #[serde(default)]
    pub transactional: bool,
}

/// Per-source evidence inside a run record.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct RunSource {
    /// Source directory.
    pub dir: String,
    /// Owner the imported rows carry.
    pub owner_uid: u32,
    /// Whether the owner came from `--map-owner`.
    pub admin_mapped: bool,
    /// The directory's own `uid`.
    pub dir_uid: u32,
    /// `SQLite` stream identity at import time.
    pub sqlite_identity: Option<FileIdentity>,
    /// `SQLite` `WAL` sidecar identity at import time, when the snapshot
    /// carried frames. A post-run writer that only commits to the `WAL`
    /// leaves the main database untouched, so this is the only evidence
    /// `verify` can catch it by. Absent in records written before the
    /// sidecar identity was journaled.
    #[serde(default)]
    pub sqlite_wal_identity: Option<FileIdentity>,
    /// `JSONL` stream identity at import time.
    pub jsonl_identity: Option<FileIdentity>,
    /// Rows read from the `SQLite` stream.
    pub sqlite_rows_read: u64,
    /// Records read from the `JSONL` stream (recovery input).
    pub jsonl_records_read: u64,
    /// Rows imported into the destination.
    pub imported: u64,
    /// Rows already present in the destination.
    pub duplicates_existing: u64,
    /// Rows already imported by an earlier source in the same run.
    pub duplicates_cross_source: u64,
    /// Rows dropped by the retention cutoff.
    pub retention_skipped: u64,
    /// Rows whose recorded `uid` differed from the verified owner.
    pub uid_conflicts: u64,
    /// Malformed `JSONL` records skipped during recovery.
    pub malformed_jsonl: u64,
    /// Observability evidence, when the source carried observability streams
    /// (#6605 phase 5).
    #[serde(default)]
    pub observability: Option<ObservabilitySourceStats>,
}

/// Per-source observability evidence inside a run record (#6605 phase 5).
///
/// There is no `uid_conflicts` counter: v1 observability rows record no uid,
/// so there is nothing to compare the verified owner against.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ObservabilitySourceStats {
    /// Observability `SQLite` stream identity at import time.
    pub sqlite_identity: Option<FileIdentity>,
    /// Observability `SQLite` `WAL` sidecar identity at import time, when
    /// the snapshot carried frames — the v1 observability writer reuses the
    /// security store's `WAL`-mode `SqliteStore`, so a post-run writer can
    /// commit solely to `observability.db-wal`.
    #[serde(default)]
    pub sqlite_wal_identity: Option<FileIdentity>,
    /// Observability `JSONL` stream identity at import time.
    pub jsonl_identity: Option<FileIdentity>,
    /// Rows read from the observability `SQLite` stream.
    pub sqlite_rows_read: u64,
    /// Records read from the observability `JSONL` stream (recovery input).
    pub jsonl_records_read: u64,
    /// Rows imported into the observability system store.
    pub imported: u64,
    /// Rows already present in the observability system store.
    pub duplicates_existing: u64,
    /// Rows already imported by an earlier source in the same run.
    pub duplicates_cross_source: u64,
    /// Rows dropped by the retention cutoff.
    pub retention_skipped: u64,
    /// Malformed observability `JSONL` records skipped during recovery.
    pub malformed_jsonl: u64,
}

/// Run-wide counters.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct RunTotals {
    /// Rows imported into the destination.
    pub imported: u64,
    /// Rows already present in the destination.
    pub duplicates_existing: u64,
    /// Rows already imported by an earlier source in the same run.
    pub duplicates_cross_source: u64,
    /// Rows dropped by the retention cutoff.
    pub retention_skipped: u64,
    /// Rows whose recorded `uid` differed from the verified owner.
    pub uid_conflicts: u64,
    /// Malformed `JSONL` records skipped during recovery.
    pub malformed_jsonl: u64,
    /// Observability totals across sources (#6605 phase 5).
    #[serde(default)]
    pub observability: ObservabilityTotals,
}

/// Run-wide observability counters (#6605 phase 5).
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct ObservabilityTotals {
    /// Rows imported into the observability system store.
    pub imported: u64,
    /// Rows already present in the observability system store.
    pub duplicates_existing: u64,
    /// Rows already imported by an earlier source in the same run.
    pub duplicates_cross_source: u64,
    /// Rows dropped by the retention cutoff.
    pub retention_skipped: u64,
    /// Malformed observability `JSONL` records skipped during recovery.
    pub malformed_jsonl: u64,
}

fn default_true() -> bool {
    true
}

/// One journal line.
///
/// Tagged so a reader can assemble runs from durable per-batch evidence; a
/// line without `kind` is a complete run record from a journal written
/// before this format existed and still loads.
#[derive(Debug, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Line {
    /// A run started; written and fsynced before the first destination write.
    Begin {
        run_id: String,
        started_at: String,
        destination: String,
        retention_days: Option<u32>,
        sources: Vec<RunSource>,
        /// See [`RunRecord::transactional`]; defaulted so pre-provenance
        /// journals still parse.
        #[serde(default)]
        transactional: bool,
    },
    /// A destination transaction committed these inserted event rows.
    SecurityBatch {
        run_id: String,
        events: Vec<EventInsert>,
    },
    /// A destination transaction committed these inserted observability rows.
    ObservabilityBatch {
        run_id: String,
        rows: Vec<ObservabilityInsert>,
    },
    /// The run completed.
    End {
        run_id: String,
        finished_at: String,
        sources: Vec<RunSource>,
        totals: RunTotals,
    },
    /// The run was rolled back.
    Rollback { run_id: String, at: String },
}

/// Returns the journal path for a destination database.
#[must_use]
pub fn journal_path(destination: &Path) -> PathBuf {
    PathBuf::from(format!("{}.migrator-journal.jsonl", destination.display()))
}

/// Loads every run, oldest first, assembling tagged lines.
///
/// # Errors
///
/// Returns [`crate::MigratorError::Journal`] when the file exists but cannot
/// be read, when a line other than a torn final append cannot be parsed, or
/// when a line references a run that was never begun. A missing journal is an
/// empty list, not an error.
pub fn load(path: &Path) -> Result<Vec<RunRecord>, crate::MigratorError> {
    let journal_error = |reason: String| crate::MigratorError::Journal {
        path: path.display().to_string(),
        reason,
    };
    let mut file = match open_no_follow(path, OFlags::RDONLY) {
        Ok(Opened::File(file)) => file,
        Ok(Opened::Missing) => return Ok(Vec::new()),
        Err(err) => return Err(err),
    };
    let mut content = String::new();
    file.read_to_string(&mut content)
        .map_err(|err| journal_error(err.to_string()))?;
    parse_records(&content).map_err(journal_error)
}

/// Parses a whole journal body into assembled runs.
///
/// A malformed final line without a trailing newline is a torn append and is
/// ignored; any other malformed line is corruption. The error string is the
/// diagnostic, without the file path.
fn parse_records(content: &str) -> Result<Vec<RunRecord>, String> {
    let ends_with_newline = content.ends_with('\n');
    let lines: Vec<&str> = content.lines().collect();
    let last_index = lines.len().saturating_sub(1);

    let mut records: Vec<RunRecord> = Vec::new();
    let mut by_id: HashMap<String, usize> = HashMap::new();
    for (index, line) in lines.iter().enumerate() {
        let trimmed = line.trim();
        if trimmed.is_empty() {
            continue;
        }
        let value: serde_json::Value = match serde_json::from_str(trimmed) {
            Ok(value) => value,
            Err(err) => {
                // A crash mid-append can leave a torn final line. It carries
                // no trailing newline, so it was never completed and can be
                // ignored; any other malformed line is real corruption.
                if index == last_index && !ends_with_newline {
                    continue;
                }
                return Err(format!("line {}: {err}", index + 1));
            }
        };
        if value.get("kind").is_none() {
            let record: RunRecord = serde_json::from_value(value)
                .map_err(|err| format!("line {}: {err}", index + 1))?;
            by_id.insert(record.run_id.clone(), records.len());
            records.push(record);
            continue;
        }
        let line: Line =
            serde_json::from_value(value).map_err(|err| format!("line {}: {err}", index + 1))?;
        match line {
            Line::Begin {
                run_id,
                started_at,
                destination,
                retention_days,
                sources,
                transactional,
            } => {
                if by_id.contains_key(&run_id) {
                    return Err(format!("line {}: run '{run_id}' begun twice", index + 1));
                }
                by_id.insert(run_id.clone(), records.len());
                records.push(RunRecord {
                    run_id,
                    started_at,
                    finished_at: String::new(),
                    destination,
                    retention_days,
                    sources,
                    totals: RunTotals::default(),
                    imported_event_ids: Vec::new(),
                    event_inserts: Vec::new(),
                    imported_observability_rowids: Vec::new(),
                    observability_inserts: Vec::new(),
                    rolled_back: false,
                    rolled_back_at: None,
                    complete: false,
                    transactional,
                });
            }
            Line::SecurityBatch { run_id, events } => {
                let record = record_mut(&mut records, &by_id, &run_id, index)?;
                record.event_inserts.extend(events);
            }
            Line::ObservabilityBatch { run_id, rows } => {
                let record = record_mut(&mut records, &by_id, &run_id, index)?;
                record.observability_inserts.extend(rows);
            }
            Line::End {
                run_id,
                finished_at,
                sources,
                totals,
            } => {
                let record = record_mut(&mut records, &by_id, &run_id, index)?;
                record.finished_at = finished_at;
                record.sources = sources;
                record.totals = totals;
                record.complete = true;
            }
            Line::Rollback { run_id, at } => {
                let record = record_mut(&mut records, &by_id, &run_id, index)?;
                record.rolled_back = true;
                record.rolled_back_at = Some(at);
            }
        }
    }
    Ok(records)
}

fn record_mut<'a>(
    records: &'a mut [RunRecord],
    by_id: &HashMap<String, usize>,
    run_id: &str,
    index: usize,
) -> Result<&'a mut RunRecord, String> {
    let Some(position) = by_id.get(run_id) else {
        return Err(format!(
            "line {}: run '{run_id}' was never begun",
            index + 1
        ));
    };
    Ok(&mut records[*position])
}

/// Repairs the framing of a torn final append under a held write lock.
///
/// A crash mid-`write_all` can leave a partial line without its trailing
/// newline. If the bytes form a complete record, only the newline is missing
/// and it is restored; otherwise the incomplete tail is truncated to the last
/// complete line. Interior corruption is never repaired: it is returned as an
/// error before anything is appended or deleted.
fn repair_tail(file: &mut fs::File, path: &Path) -> Result<(), crate::MigratorError> {
    let journal_error = |reason: String| crate::MigratorError::Journal {
        path: path.display().to_string(),
        reason,
    };
    file.seek(std::io::SeekFrom::Start(0))?;
    let mut content = String::new();
    file.read_to_string(&mut content)
        .map_err(|err| journal_error(err.to_string()))?;
    if content.is_empty() || content.ends_with('\n') {
        parse_records(&content).map_err(journal_error)?;
        return Ok(());
    }
    let complete_len = content.rfind('\n').map_or(0, |index| index + 1);
    let (complete, tail) = content.split_at(complete_len);
    parse_records(complete).map_err(journal_error)?;
    // Only a tail that makes the journal load as a whole is a complete record
    // whose terminator was lost; any other tail is an interrupted append.
    let terminated = format!("{complete}{tail}\n");
    if !tail.trim().is_empty() && parse_records(&terminated).is_ok() {
        file.write_all(b"\n")?;
    } else {
        file.set_len(complete_len as u64)?;
    }
    file.sync_data()?;
    Ok(())
}

/// The writer side of one apply run's journal.
///
/// Holding one of these means holding the journal's exclusive lock; every
/// line is appended and fsynced before the caller's destination transaction
/// commits.
#[derive(Debug)]
pub struct RunJournal {
    path: PathBuf,
    file: fs::File,
    run_id: String,
}

impl RunJournal {
    /// Opens (creating `0600` on first use), locks and begins one run.
    ///
    /// The `begin` line is durable before this returns, so a crash after
    /// this point leaves a run that can be found and rolled back.
    ///
    /// # Errors
    ///
    /// Fails when the journal cannot be opened without following a symlink,
    /// is not a regular file, is locked by another migration operation, or
    /// cannot be written.
    pub fn begin(
        path: &Path,
        run_id: &str,
        started_at: &str,
        destination: &str,
        retention_days: Option<u32>,
        sources: Vec<RunSource>,
    ) -> Result<Self, crate::MigratorError> {
        let fresh = fs::symlink_metadata(path).is_err();
        let mut file = match open_no_follow(path, OFlags::RDWR | OFlags::CREATE | OFlags::APPEND)? {
            Opened::File(file) => file,
            Opened::Missing => unreachable!("O_CREAT always yields a file"),
        };
        if fresh {
            file.set_permissions(fs::Permissions::from_mode(0o600))?;
            sync_parent_dir(path);
        }
        lock(&file, path, FlockOperation::NonBlockingLockExclusive)?;
        // Repair a torn final append left by a crashed writer before this
        // run's own lines (and later deletion) build on the file.
        repair_tail(&mut file, path)?;
        let mut journal = Self {
            path: path.to_path_buf(),
            file,
            run_id: run_id.to_owned(),
        };
        journal.write(&Line::Begin {
            run_id: run_id.to_owned(),
            started_at: started_at.to_owned(),
            destination: destination.to_owned(),
            retention_days,
            sources,
            transactional: true,
        })?;
        Ok(journal)
    }

    /// The id of the run this journal is recording.
    #[must_use]
    pub fn run_id(&self) -> &str {
        &self.run_id
    }

    /// Records event rows a destination transaction is about to commit.
    ///
    /// Must be called while that transaction is still open; the line is
    /// fsynced before the caller commits, so the journal never lags a
    /// committed batch.
    ///
    /// # Errors
    ///
    /// Propagates journal write failures, which the caller must treat as a
    /// failed batch (roll the destination transaction back).
    pub fn security_batch(&mut self, events: &[EventInsert]) -> Result<(), crate::MigratorError> {
        if events.is_empty() {
            return Ok(());
        }
        self.write(&Line::SecurityBatch {
            run_id: self.run_id.clone(),
            events: events.to_vec(),
        })
    }

    /// Records observability rows a destination transaction is about to
    /// commit; see [`Self::security_batch`].
    ///
    /// # Errors
    ///
    /// Propagates journal write failures, which the caller must treat as a
    /// failed batch (roll the destination transaction back).
    pub fn observability_batch(
        &mut self,
        rows: &[ObservabilityInsert],
    ) -> Result<(), crate::MigratorError> {
        if rows.is_empty() {
            return Ok(());
        }
        self.write(&Line::ObservabilityBatch {
            run_id: self.run_id.clone(),
            rows: rows.to_vec(),
        })
    }

    /// Closes the run.
    ///
    /// # Errors
    ///
    /// Propagates journal write failures.
    pub fn finish(
        &mut self,
        finished_at: &str,
        sources: Vec<RunSource>,
        totals: &RunTotals,
    ) -> Result<(), crate::MigratorError> {
        self.write(&Line::End {
            run_id: self.run_id.clone(),
            finished_at: finished_at.to_owned(),
            sources,
            totals: totals.clone(),
        })
    }

    fn write(&mut self, line: &Line) -> Result<(), crate::MigratorError> {
        write_line(&mut self.file, line, &self.path)
    }
}

/// A journal lock held by `verify` or `rollback`.
///
/// `apply` holds the exclusive lock through [`RunJournal`], and `rollback`
/// takes it exclusively too because it appends evidence. `verify` only reads,
/// so it takes a shared lock: it still excludes writers, but concurrent
/// readers do not exclude each other.
pub struct JournalLock {
    path: PathBuf,
    file: fs::File,
}

impl JournalLock {
    /// Locks an existing journal for reading; `None` when it does not exist.
    ///
    /// The lock is shared, so a second reader proceeds while writers stay
    /// excluded.
    ///
    /// # Errors
    ///
    /// Fails when the journal cannot be opened or is locked for writing.
    pub fn acquire_read(path: &Path) -> Result<Option<Self>, crate::MigratorError> {
        Self::acquire(path, OFlags::RDONLY, FlockOperation::NonBlockingLockShared)
    }

    /// Locks an existing journal for appending; `None` when it does not
    /// exist.
    ///
    /// # Errors
    ///
    /// Fails when the journal cannot be opened or is locked.
    pub fn acquire_write(path: &Path) -> Result<Option<Self>, crate::MigratorError> {
        let Some(mut lock) = Self::acquire(
            path,
            OFlags::RDWR | OFlags::APPEND,
            FlockOperation::NonBlockingLockExclusive,
        )?
        else {
            return Ok(None);
        };
        // A writer must not append markers to, or delete rows recorded by, a
        // journal whose last line is torn: repair the framing first.
        repair_tail(&mut lock.file, path)?;
        Ok(Some(lock))
    }

    fn acquire(
        path: &Path,
        flags: OFlags,
        operation: FlockOperation,
    ) -> Result<Option<Self>, crate::MigratorError> {
        match open_no_follow(path, flags)? {
            Opened::Missing => Ok(None),
            Opened::File(file) => {
                lock(&file, path, operation)?;
                Ok(Some(Self {
                    path: path.to_path_buf(),
                    file,
                }))
            }
        }
    }

    /// Appends a rollback marker; requires the write lock.
    ///
    /// # Errors
    ///
    /// Propagates journal write failures.
    pub fn append_rollback(&mut self, run_id: &str, at: &str) -> Result<(), crate::MigratorError> {
        let line = Line::Rollback {
            run_id: run_id.to_owned(),
            at: at.to_owned(),
        };
        write_line(&mut self.file, &line, &self.path)
    }
}

/// The outcome of a no-follow journal open.
enum Opened {
    /// An open, validated journal file.
    File(fs::File),
    /// No journal exists (only possible without `O_CREAT`).
    Missing,
}

/// Opens the journal without following symlinks and without blocking on a
/// FIFO.
///
/// The journal sits beside the destination database, and an explicit
/// `--destination` can place that in a directory another user controls; the
/// migrator normally runs as root, so a following open would let that user
/// aim the append at an arbitrary file (also skipping the `0600`
/// protection). `O_NONBLOCK` makes a planted FIFO fail its type check
/// immediately instead of hanging the run waiting for a reader.
fn open_no_follow(path: &Path, flags: OFlags) -> Result<Opened, crate::MigratorError> {
    let journal_error = |reason: String| crate::MigratorError::Journal {
        path: path.display().to_string(),
        reason,
    };
    let fd = rustix::fs::open(
        path,
        flags | OFlags::NOFOLLOW | OFlags::NONBLOCK | OFlags::CLOEXEC,
        Mode::RUSR | Mode::WUSR,
    )
    .map_err(|err| {
        if err == rustix::io::Errno::NOENT {
            "missing".to_owned()
        } else if err == rustix::io::Errno::LOOP {
            "is a symlink — refusing to use".to_owned()
        } else if err == rustix::io::Errno::NXIO {
            // O_WRONLY|O_NONBLOCK on a FIFO with no reader.
            "is not a regular file".to_owned()
        } else {
            err.to_string()
        }
    });
    let fd = match fd {
        Ok(fd) => fd,
        Err(reason) if reason == "missing" => return Ok(Opened::Missing),
        Err(reason) => return Err(journal_error(reason)),
    };
    let file = fs::File::from(fd);
    let meta = file
        .metadata()
        .map_err(|err| journal_error(err.to_string()))?;
    if !meta.is_file() {
        return Err(journal_error("is not a regular file".to_owned()));
    }
    Ok(Opened::File(file))
}

/// Takes the journal lock without waiting.
fn lock(
    file: &fs::File,
    path: &Path,
    operation: FlockOperation,
) -> Result<(), crate::MigratorError> {
    rustix::fs::flock(file, operation).map_err(|err| crate::MigratorError::Journal {
        path: path.display().to_string(),
        reason: if err == rustix::io::Errno::WOULDBLOCK || err == rustix::io::Errno::AGAIN {
            LOCKED.to_owned()
        } else {
            err.to_string()
        },
    })
}

/// Appends one JSON line and fsyncs it.
fn write_line(file: &mut fs::File, line: &Line, path: &Path) -> Result<(), crate::MigratorError> {
    let mut text = serde_json::to_string(line).map_err(|err| crate::MigratorError::Journal {
        path: path.display().to_string(),
        reason: err.to_string(),
    })?;
    text.push('\n');
    file.write_all(text.as_bytes())?;
    file.sync_data()?;
    Ok(())
}

/// Best-effort fsync of the journal's parent directory, so a freshly created
/// journal survives a crash.
fn sync_parent_dir(path: &Path) {
    let Some(parent) = path.parent() else {
        return;
    };
    if let Ok(dir) = fs::File::open(parent) {
        let _ = dir.sync_all();
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_journal() -> (tempfile::TempDir, PathBuf) {
        let temp = tempfile::tempdir().unwrap();
        let path = journal_path(&temp.path().join("security-events.db"));
        (temp, path)
    }

    fn begin(path: &Path, run_id: &str) -> RunJournal {
        RunJournal::begin(
            path,
            run_id,
            "2026-10-08T00:00:00Z",
            "/dest/security-events.db",
            Some(30),
            vec![],
        )
        .unwrap()
    }

    fn make_fifo(path: &Path) {
        // `mkfifoat` is a syscall wrapper on Linux; Apple targets do not
        // expose it, so they fall back to the `mkfifo` tool.
        #[cfg(any(target_os = "linux", target_os = "android"))]
        rustix::fs::mkfifoat(
            rustix::fs::CWD,
            path,
            rustix::fs::Mode::RUSR | rustix::fs::Mode::WUSR,
        )
        .unwrap_or_else(|err| panic!("mkfifo {} failed: {err}", path.display()));
        #[cfg(not(any(target_os = "linux", target_os = "android")))]
        {
            let status = std::process::Command::new("mkfifo")
                .arg(path)
                .status()
                .expect("mkfifo runs");
            assert!(status.success(), "mkfifo {} failed", path.display());
        }
    }

    fn event(id: &str) -> EventInsert {
        EventInsert {
            event_id: id.to_owned(),
            owner_uid: 1001,
        }
    }

    fn observability(id: i64) -> ObservabilityInsert {
        ObservabilityInsert {
            id,
            owner_uid: 1001,
            hook: "h".to_owned(),
            observed_at: "2026-10-08T00:00:00Z".to_owned(),
            observed_at_epoch: 0.0,
            session_id: "s".to_owned(),
            run_id: "r".to_owned(),
            metrics_json: "{}".to_owned(),
            metadata_json: "{}".to_owned(),
            call_id: None,
            tool_call_id: None,
        }
    }

    #[test]
    fn begin_batches_and_end_assemble_one_run() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal.security_batch(&[event("e1"), event("e2")]).unwrap();
        journal.observability_batch(&[observability(7)]).unwrap();
        journal
            .finish("2026-10-08T00:00:09Z", vec![], &RunTotals::default())
            .unwrap();
        drop(journal);

        let records = load(&path).unwrap();
        assert_eq!(records.len(), 1);
        assert_eq!(records[0].run_id, "r1");
        assert!(records[0].complete);
        assert_eq!(records[0].event_inserts, [event("e1"), event("e2")]);
        assert_eq!(records[0].observability_inserts.len(), 1);
        assert!(!records[0].rolled_back);
    }

    /// A crash after some batches commits leaves those rows owned by the run.
    #[test]
    fn an_unfinished_run_keeps_the_batches_it_journaled() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal.security_batch(&[event("e1")]).unwrap();
        drop(journal); // simulated crash: no `end` line

        let records = load(&path).unwrap();
        assert_eq!(records.len(), 1);
        assert!(!records[0].complete);
        assert_eq!(records[0].event_inserts, [event("e1")]);
    }

    #[test]
    fn rollback_marks_are_appended_not_rewritten() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal
            .finish("2026-10-08T00:00:09Z", vec![], &RunTotals::default())
            .unwrap();
        drop(journal);

        let mut lock = JournalLock::acquire_write(&path).unwrap().unwrap();
        lock.append_rollback("r1", "2026-10-08T01:00:00Z").unwrap();
        drop(lock);

        let records = load(&path).unwrap();
        assert!(records[0].rolled_back);
        assert_eq!(
            records[0].rolled_back_at.as_deref(),
            Some("2026-10-08T01:00:00Z")
        );
    }

    #[test]
    fn a_missing_journal_loads_as_empty() {
        let (_temp, path) = temp_journal();
        assert!(load(&path).unwrap().is_empty());
        assert!(JournalLock::acquire_read(&path).unwrap().is_none());
    }

    #[test]
    fn the_journal_is_created_private() {
        let (_temp, path) = temp_journal();
        let journal = begin(&path, "r1");
        drop(journal);
        let mode = fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode, 0o600);
    }

    #[test]
    fn the_lock_is_exclusive() {
        let (_temp, path) = temp_journal();
        let journal = begin(&path, "r1");
        let second = JournalLock::acquire_read(&path);
        assert!(second.is_err(), "a second operation must not enter");
        drop(journal);
        assert!(JournalLock::acquire_read(&path).unwrap().is_some());
    }

    #[test]
    fn readers_do_not_exclude_each_other_and_writers_still_do() {
        let (_temp, path) = temp_journal();
        drop(begin(&path, "r1"));
        let first = JournalLock::acquire_read(&path).unwrap().unwrap();
        let second = JournalLock::acquire_read(&path).unwrap();
        assert!(
            second.is_some(),
            "two read-only verifies may inspect the journal together"
        );
        assert!(JournalLock::acquire_write(&path).is_err());
        drop((first, second));
        assert!(JournalLock::acquire_write(&path).unwrap().is_some());
    }

    /// A planted FIFO must be rejected without blocking the run.
    #[test]
    fn a_fifo_journal_is_rejected_without_blocking() {
        let (temp, path) = temp_journal();
        make_fifo(&path);
        let err = RunJournal::begin(
            &path,
            "r1",
            "2026-10-08T00:00:00Z",
            &temp.path().display().to_string(),
            None,
            vec![],
        )
        .expect_err("a FIFO journal must be rejected");
        assert!(err.to_string().contains("regular file"), "{err}");
    }

    /// A journal written before tagged lines existed still loads as a
    /// complete run.
    #[test]
    fn a_phase_one_journal_line_still_loads() {
        let (_temp, path) = temp_journal();
        fs::write(
            &path,
            concat!(
                r#"{"run_id":"r1","started_at":"2026-10-08T00:00:00Z","#,
                r#""finished_at":"2026-10-08T00:00:01Z","#,
                r#""destination":"/dest/security-events.db","retention_days":30,"#,
                r#""sources":[{"dir":"/src","owner_uid":1001,"admin_mapped":false,"#,
                r#""dir_uid":1001,"sqlite_identity":null,"jsonl_identity":null,"#,
                r#""sqlite_rows_read":1,"jsonl_records_read":0,"imported":1,"#,
                r#""duplicates_existing":0,"duplicates_cross_source":0,"#,
                r#""retention_skipped":0,"uid_conflicts":0,"malformed_jsonl":0}],"#,
                r#""totals":{"imported":1,"duplicates_existing":0,"#,
                r#""duplicates_cross_source":0,"retention_skipped":0,"#,
                r#""uid_conflicts":0,"malformed_jsonl":0},"#,
                r#""imported_event_ids":["e1"],"rolled_back":false,"#,
                r#""rolled_back_at":null}"#,
                "\n"
            ),
        )
        .unwrap();

        let records = load(&path).unwrap();
        assert_eq!(records.len(), 1);
        assert!(records[0].complete);
        assert_eq!(records[0].imported_event_ids, ["e1"]);
        assert!(
            records[0].event_inserts.is_empty(),
            "the legacy line has no batch evidence"
        );
        assert!(
            records[0].imported_observability_rowids.is_empty(),
            "the legacy line names no observability rows"
        );
        assert!(records[0].sources[0].observability.is_none());
        assert_eq!(records[0].totals.observability.imported, 0);
    }

    #[test]
    fn a_torn_final_append_is_ignored_but_interior_corruption_is_not() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal
            .finish("2026-10-08T00:00:09Z", vec![], &RunTotals::default())
            .unwrap();
        drop(journal);

        let mut content = fs::read_to_string(&path).unwrap();
        content.push_str("{\"kind\":\"security_batch\",\"run_id\":\"r1\",\"ev");
        fs::write(&path, &content).unwrap();
        assert_eq!(load(&path).unwrap().len(), 1, "torn tail is ignored");

        let mut corrupted = content.clone();
        corrupted.push('\n');
        corrupted.push_str("{not json}\n");
        fs::write(&path, &corrupted).unwrap();
        assert!(
            load(&path).is_err(),
            "a completed malformed line is corruption"
        );
    }

    #[test]
    fn a_batch_for_an_unknown_run_is_corruption() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal
            .finish("2026-10-08T00:00:09Z", vec![], &RunTotals::default())
            .unwrap();
        drop(journal);
        let mut content = fs::read_to_string(&path).unwrap();
        content.push_str(r#"{"kind":"rollback","run_id":"ghost","at":"x"}"#);
        content.push('\n');
        fs::write(&path, &content).unwrap();
        assert!(load(&path).is_err());
    }

    /// A torn final append must not swallow the next run: `begin` repairs the
    /// boundary before it appends, so the ignored tail never becomes an
    /// interior malformed line.
    #[test]
    fn a_torn_tail_is_truncated_before_the_next_begin() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal
            .finish("2026-10-08T00:00:09Z", vec![], &RunTotals::default())
            .unwrap();
        drop(journal);

        let mut content = fs::read_to_string(&path).unwrap();
        content.push_str(r#"{"kind":"security_batch","run_id":"r1","events":[{"event_id":"x"#);
        fs::write(&path, &content).unwrap();

        let mut journal = begin(&path, "r2");
        journal.security_batch(&[event("e2")]).unwrap();
        journal
            .finish("2026-10-08T00:00:19Z", vec![], &RunTotals::default())
            .unwrap();
        drop(journal);

        let records = load(&path).unwrap();
        assert_eq!(records.len(), 2, "both runs remain loadable");
        assert!(records[0].complete && records[1].complete);
        assert_eq!(records[1].event_inserts, [event("e2")]);
    }

    /// A complete record that only lost its trailing newline is completed,
    /// not discarded: the evidence it carries is preserved.
    #[test]
    fn a_complete_tail_missing_its_newline_keeps_its_evidence() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal.security_batch(&[event("e1")]).unwrap();
        journal
            .finish("2026-10-08T00:00:09Z", vec![], &RunTotals::default())
            .unwrap();
        drop(journal);

        let content = fs::read_to_string(&path).unwrap();
        fs::write(&path, content.trim_end_matches('\n')).unwrap();
        assert!(
            load(&path).unwrap()[0].complete,
            "a torn tail still loads as before"
        );

        let journal = begin(&path, "r2");
        drop(journal);

        let records = load(&path).unwrap();
        assert_eq!(records.len(), 2);
        assert!(records[0].complete, "the unterminated record kept its end");
        assert_eq!(records[0].event_inserts, [event("e1")]);
        assert_eq!(records[1].run_id, "r2");
    }

    /// Rollback repairs the boundary before appending its marker, so a torn
    /// tail cannot break the record it is about to write.
    #[test]
    fn a_torn_tail_is_repaired_before_a_rollback_marker() {
        let (_temp, path) = temp_journal();
        let mut journal = begin(&path, "r1");
        journal.security_batch(&[event("e1")]).unwrap();
        drop(journal);

        let mut content = fs::read_to_string(&path).unwrap();
        content.push_str(r#"{"kind":"observability_batch","run_id":"r1","ro"#);
        fs::write(&path, &content).unwrap();

        let mut lock = JournalLock::acquire_write(&path).unwrap().unwrap();
        lock.append_rollback("r1", "2026-10-08T00:00:09Z").unwrap();
        drop(lock);

        let records = load(&path).unwrap();
        assert_eq!(records.len(), 1);
        assert!(records[0].rolled_back);
        assert_eq!(records[0].event_inserts, [event("e1")]);
    }
}
