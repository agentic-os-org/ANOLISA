//! Source validation and stream reading.
//!
//! A source directory is only trusted after its stream files survive the
//! checks the design contract demands: regular files, no symlinks, no extra
//! hard links, not world-writable, owned by the directory's user, not written
//! to recently, and a schema revision the migrator understands. Reading is
//! always `SQLite`-first with `JSONL` as explicit gap recovery, because the
//! two streams were an independent fail-open dual write in v1 (#6605).
//!
//! Validation and reading are bound to one object per file: every stream
//! file is opened once with `O_NOFOLLOW` and checked through the descriptor's
//! own `fstat`, `JSONL` recovery reads the held descriptor, and the `SQLite`
//! pass reads a private snapshot copied through it. `SQLite` resolves
//! pathnames itself at open time, so a path-based reopen would follow
//! whatever the (user-controlled) source directory holds by then; the
//! snapshot is the exact object that passed validation.

use std::ffi::{OsStr, OsString};
use std::fs::{self, File, OpenOptions};
use std::io::{BufRead, BufReader, Seek as _, SeekFrom};
use std::os::unix::ffi::OsStrExt as _;
use std::os::unix::fs::{MetadataExt, PermissionsExt};
use std::path::{Path, PathBuf};

use asc_event_log::jsonl::is_backup_suffix;
use asc_observability::OBSERVABILITY_SQLITE_SCHEMA_VERSION;
use asc_security_events::{
    SECURITY_EVENTS_SQLITE_SCHEMA_VERSION,
    config::{DEFAULT_SECURITY_STREAM, FALLBACK_DIR_NAME, stream_db_path_in, stream_log_path_in},
};
use rusqlite::{Connection, OpenFlags};
use rustix::fs::AtFlags;

use crate::discovery::{DiscoveredSource, RejectedSource};

/// Rows per source read batch, matching the library migrator's batch size.
pub const SOURCE_BATCH_SIZE: i64 = 5000;

/// Columns without which a security-events source table can be interpreted.
const REQUIRED_COLUMNS: &[&str] = &[
    "event_id",
    "event_type",
    "category",
    "result",
    "timestamp",
    "timestamp_epoch",
    "pid",
    "uid",
    "details",
];

/// Columns without which an observability source table can be interpreted.
///
/// `call_id` and `tool_call_id` are read as `NULL`s when absent, mirroring the
/// optional correlation columns of the security-events reader.
const OBSERVABILITY_REQUIRED_COLUMNS: &[&str] = &[
    "hook",
    "observed_at",
    "observed_at_epoch",
    "session_id",
    "run_id",
    "metrics_json",
    "metadata_json",
];

/// Identity of one stream file, captured for journal evidence.
///
/// The nanosecond timestamps and `ctime` are what make same-size drift
/// detectable: a `WAL` checkpoint/restart or an in-place rewrite can leave
/// size and seconds-resolution `mtime` unchanged, while restoring the exact
/// `mtime` still moves `ctime`. They are defaulted on load so journals
/// written before they were recorded still parse (and compare on the coarse
/// fields only).
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize, serde::Deserialize)]
pub struct FileIdentity {
    /// `st_dev` of the file.
    pub dev: u64,
    /// `st_ino` of the file.
    pub ino: u64,
    /// Size in bytes at scan time.
    pub size: u64,
    /// Modification time in epoch seconds at scan time.
    pub mtime: i64,
    /// Nanoseconds part of the modification time.
    #[serde(default)]
    pub mtime_nsec: i64,
    /// Inode-change time in epoch seconds.
    #[serde(default)]
    pub ctime: i64,
    /// Nanoseconds part of the inode-change time.
    #[serde(default)]
    pub ctime_nsec: i64,
}

impl FileIdentity {
    /// Whether `meta` still describes the same file generation.
    ///
    /// A journal written before the fine-grained fields existed carries
    /// zeroes in all of them; a real file's `ctime` is never the epoch, so
    /// that is the marker for coarse-only evidence. Everything captured with
    /// the rich identity compares every field, including a whole-second
    /// `mtime` whose nanosecond part happens to be zero.
    #[must_use]
    pub fn matches_metadata(&self, meta: &fs::Metadata) -> bool {
        let coarse = self.dev == meta.dev()
            && self.ino == meta.ino()
            && self.size == meta.size()
            && self.mtime == meta.mtime();
        if self.ctime == 0 && self.ctime_nsec == 0 {
            return coarse;
        }
        coarse
            && self.mtime_nsec == meta.mtime_nsec()
            && self.ctime == meta.ctime()
            && self.ctime_nsec == meta.ctime_nsec()
    }
}

/// Captures the full identity of an open file.
fn identity_of(meta: &fs::Metadata) -> FileIdentity {
    FileIdentity {
        dev: meta.dev(),
        ino: meta.ino(),
        size: meta.size(),
        mtime: meta.mtime(),
        mtime_nsec: meta.mtime_nsec(),
        ctime: meta.ctime(),
        ctime_nsec: meta.ctime_nsec(),
    }
}

/// One validated source, with what the plan needs to know about it.
#[derive(Debug)]
pub struct SourceScan {
    /// The source directory.
    pub dir: PathBuf,
    /// Owner the imported rows will carry.
    pub owner_uid: u32,
    /// Whether the owner came from `--map-owner`.
    pub admin_mapped: bool,
    /// The directory's own `uid`.
    pub dir_uid: u32,
    /// Validated `SQLite` stream, when present.
    pub sqlite: Option<SqliteScan>,
    /// Validated `JSONL` stream, when present.
    pub jsonl: Option<JsonlScan>,
    /// Validated observability streams, when the directory carries any
    /// (#6605 phase 5).
    pub observability: Option<ObservabilityScan>,
}

/// The observability streams of a source (#6605 phase 5).
#[derive(Debug)]
pub struct ObservabilityScan {
    /// Validated observability `SQLite` stream, when present.
    pub sqlite: Option<ObservabilitySqliteScan>,
    /// Validated observability `JSONL` stream (explicit recovery input),
    /// when present.
    pub jsonl: Option<JsonlScan>,
}

/// The observability `SQLite` side of a source.
#[derive(Debug)]
pub struct ObservabilitySqliteScan {
    /// Database path, as discovered.
    pub path: PathBuf,
    /// Identity of the validated file, captured through its descriptor.
    pub identity: FileIdentity,
    /// Identity of the frame-bearing `WAL` sidecar that was snapshotted,
    /// when there was one. The v1 observability writer reuses the security
    /// store's `WAL`-mode `SqliteStore`, so a post-run writer can commit
    /// solely to `observability.db-wal` while the main file stays
    /// byte-identical.
    pub wal_identity: Option<FileIdentity>,
    /// Schema revision the source declares.
    pub user_version: u32,
    /// Rows in `observability_events` at scan time.
    pub rows: u64,
    /// Private snapshot of the validated database the import reads.
    snapshot: SqliteSnapshot,
}

impl ObservabilitySqliteScan {
    /// The snapshot database the import passes must read.
    pub(crate) fn snapshot_db(&self) -> &Path {
        &self.snapshot.db
    }
}

/// One observability source row, exactly as the source stored it.
///
/// The v1 stream records no owner and no stable identifier: the verified
/// owner comes from the source directory, and identity is the row's full
/// content (#6605).
#[derive(Debug, Clone)]
pub struct ObservabilitySourceRow {
    /// Hook name as stored.
    pub hook: String,
    /// Wire-format observation timestamp.
    pub observed_at: String,
    /// Observation timestamp as epoch seconds.
    pub observed_at_epoch: f64,
    /// Session correlation.
    pub session_id: String,
    /// Run correlation.
    pub run_id: String,
    /// Serialized metrics object, verbatim.
    pub metrics_json: String,
    /// Serialized metadata object, verbatim.
    pub metadata_json: String,
    /// Optional LLM call correlation.
    pub call_id: Option<String>,
    /// Optional tool call correlation.
    pub tool_call_id: Option<String>,
}

/// The `SQLite` side of a source.
#[derive(Debug)]
pub struct SqliteScan {
    /// Database path, as discovered.
    pub path: PathBuf,
    /// Identity of the validated file, captured through its descriptor.
    pub identity: FileIdentity,
    /// Identity of the frame-bearing `WAL` sidecar that was snapshotted,
    /// when there was one. A post-run writer that only commits to the
    /// `WAL` leaves the main database untouched, so this is the only
    /// evidence that can catch it.
    pub wal_identity: Option<FileIdentity>,
    /// Schema revision the source declares.
    pub user_version: u32,
    /// Rows in `security_events` at scan time.
    pub rows: u64,
    /// Private snapshot of the validated database the import reads.
    snapshot: SqliteSnapshot,
}

impl SqliteScan {
    /// The snapshot database the import passes must read.
    pub(crate) fn snapshot_db(&self) -> &Path {
        &self.snapshot.db
    }
}

/// The `JSONL` side of a source.
#[derive(Debug)]
pub struct JsonlScan {
    /// Main log path.
    pub path: PathBuf,
    /// Rotated backups, oldest-name first.
    pub backups: Vec<PathBuf>,
    /// File identity of the main log.
    pub identity: FileIdentity,
    /// Non-empty lines in the main log and its backups at scan time.
    pub records: u64,
    /// The validated descriptors of the main log and its backups, in read
    /// order. Recovery reads these, never a fresh pathname open.
    streams: Vec<ValidatedFile>,
}

/// A source directory opened once and every stream opened relative to it.
///
/// Discovery decides *which* directory is the source; this descriptor is the
/// object the import actually reads. Opening stream names with `openat`
/// against it means a directory swapped between discovery and validation
/// cannot redirect a read, and the `O_NOFOLLOW` open plus owner check reject
/// a substituted directory outright.
#[derive(Debug)]
struct SourceDir {
    /// The path as discovered, for messages and for opening relative names.
    path: PathBuf,
    /// Held descriptor; `openat`/`statat` are relative to this object.
    file: File,
}

impl SourceDir {
    /// Opens and validates the directory itself.
    #[cfg(test)]
    fn open(path: &Path) -> Result<Self, String> {
        let fd = rustix::fs::open(
            path,
            rustix::fs::OFlags::RDONLY
                | rustix::fs::OFlags::DIRECTORY
                | rustix::fs::OFlags::NOFOLLOW
                | rustix::fs::OFlags::CLOEXEC,
            rustix::fs::Mode::empty(),
        )
        .map_err(|err| {
            // `O_NOFOLLOW|O_DIRECTORY` reports a symlink as ENOTDIR on Linux,
            // so name the substitution instead of a bare errno.
            if err == rustix::io::Errno::NOTDIR {
                format!(
                    "{}: is not a directory (or is a symlink) — refusing to use",
                    path.display()
                )
            } else {
                open_error(path, err)
            }
        })?;
        let file = File::from(fd);
        let meta = file
            .metadata()
            .map_err(|err| format!("{}: cannot stat: {err}", path.display()))?;
        if !meta.is_dir() {
            return Err(format!("{}: is not a directory", path.display()));
        }
        Ok(Self {
            path: path.to_path_buf(),
            file,
        })
    }

    /// Takes a duplicate of the descriptor discovery opened.
    ///
    /// The source pathname is checked separately ([`confirm_discovered_dir`]);
    /// this object is the one discovery classified, so a pathname that was
    /// re-pointed afterwards cannot substitute a different directory.
    fn from_discovered(source: &DiscoveredSource) -> Result<Self, String> {
        let file = source.dir_file.try_clone().map_err(|err| {
            format!(
                "{}: cannot use the discovered directory: {err}",
                source.dir.display()
            )
        })?;
        let meta = file
            .metadata()
            .map_err(|err| format!("{}: cannot stat: {err}", source.dir.display()))?;
        if !meta.is_dir() {
            return Err(format!("{}: is not a directory", source.dir.display()));
        }
        Ok(Self {
            path: source.dir.clone(),
            file,
        })
    }

    /// The discovery-time owner of the directory this descriptor names.
    fn owner_uid(&self) -> Result<u32, String> {
        self.file
            .metadata()
            .map(|meta| meta.uid())
            .map_err(|err| format!("{}: cannot stat: {err}", self.path.display()))
    }

    fn display(&self, name: &OsStr) -> PathBuf {
        self.path.join(name)
    }

    /// Whether `name` exists (a symlink or FIFO counts and is rejected by the
    /// open that follows).
    fn exists(&self, name: &OsStr) -> bool {
        rustix::fs::statat(&self.file, name, AtFlags::SYMLINK_NOFOLLOW).is_ok()
    }

    /// The full identity of `name` right now, without following a symlink.
    ///
    /// The entry is opened relative to the held directory descriptor and
    /// `fstat`ed, so the timestamps come from the same representation as
    /// every other identity in the journal.
    fn identity_now(&self, name: &OsStr) -> Option<FileIdentity> {
        let fd = rustix::fs::openat(
            &self.file,
            name,
            rustix::fs::OFlags::RDONLY
                | rustix::fs::OFlags::NOFOLLOW
                | rustix::fs::OFlags::NONBLOCK
                | rustix::fs::OFlags::CLOEXEC,
            rustix::fs::Mode::empty(),
        )
        .ok()?;
        let file = File::from(fd);
        file.metadata().ok().map(|meta| identity_of(&meta))
    }

    /// Opens one stream name relative to this directory, without following
    /// symlinks and without blocking on a FIFO.
    fn open_stream(&self, name: &OsStr, dir_uid: u32) -> Result<ValidatedFile, String> {
        ValidatedFile::open_at(self, name, dir_uid)
    }

    /// Opens one stream name, treating a missing entry as absent.
    fn open_optional_stream(
        &self,
        name: &OsStr,
        dir_uid: u32,
    ) -> Result<Option<ValidatedFile>, String> {
        let fd = rustix::fs::openat(
            &self.file,
            name,
            rustix::fs::OFlags::RDONLY
                | rustix::fs::OFlags::NOFOLLOW
                | rustix::fs::OFlags::NONBLOCK
                | rustix::fs::OFlags::CLOEXEC,
            rustix::fs::Mode::empty(),
        );
        let fd = match fd {
            Ok(fd) => fd,
            Err(rustix::io::Errno::NOENT) => return Ok(None),
            Err(err) => return Err(open_error(&self.display(name), err)),
        };
        ValidatedFile::from_fd(self.display(name), fd, dir_uid).map(Some)
    }

    /// The names of rotated backups of `stem`, sorted.
    fn backup_names(&self, stem: &OsStr) -> Vec<OsString> {
        let Ok(dir) = rustix::fs::Dir::read_from(&self.file) else {
            return Vec::new();
        };
        let stem = stem.as_bytes();
        let mut names: Vec<OsString> = dir
            .flatten()
            .filter_map(|entry| {
                let name = entry.file_name().to_bytes().to_vec();
                let suffix = name.strip_prefix(stem)?;
                let suffix = suffix.strip_prefix(b".")?;
                if is_backup_suffix(std::str::from_utf8(suffix).ok()?) {
                    Some(OsString::from(OsStr::from_bytes(&name)))
                } else {
                    None
                }
            })
            .collect();
        names.sort();
        names
    }
}

/// A stream file opened with `O_NOFOLLOW` and checked through `fstat`.
#[derive(Debug)]
struct ValidatedFile {
    /// The path as discovered, for messages and ordering.
    path: PathBuf,
    /// The held descriptor; reading it is bound to the validated object.
    file: File,
    /// Identity captured from the descriptor's own `fstat`.
    identity: FileIdentity,
}

impl ValidatedFile {
    /// Opens one stream file relative to its validated directory, without
    /// following symlinks, without blocking on a FIFO, and applies the
    /// per-file trust checks to the descriptor itself.
    fn open_at(dir: &SourceDir, name: &OsStr, dir_uid: u32) -> Result<Self, String> {
        let display = dir.display(name);
        let fd = rustix::fs::openat(
            &dir.file,
            name,
            rustix::fs::OFlags::RDONLY
                | rustix::fs::OFlags::NOFOLLOW
                // A planted FIFO then fails its type check instead of hanging
                // the migrator waiting for a writer.
                | rustix::fs::OFlags::NONBLOCK
                | rustix::fs::OFlags::CLOEXEC,
            rustix::fs::Mode::empty(),
        )
        .map_err(|err| open_error(&display, err))?;
        Self::from_fd(display, fd, dir_uid)
    }

    fn from_fd(path: PathBuf, fd: rustix::fd::OwnedFd, dir_uid: u32) -> Result<Self, String> {
        let file = File::from(fd);
        let meta = file
            .metadata()
            .map_err(|err| format!("{}: cannot stat: {err}", path.display()))?;
        check_stream_metadata(&path, &meta, dir_uid)?;
        Ok(Self {
            path,
            file,
            identity: identity_of(&meta),
        })
    }
}

/// Confirms the discovered pathname still names the object discovery opened.
///
/// The final component must not be a symlink, and the path must resolve to
/// the same device and inode as the descriptor discovery retained. Checking
/// the resolved object closes the substitution hole an ancestor symlink
/// leaves: `O_NOFOLLOW` only protects the last component.
fn confirm_discovered_dir(source: &DiscoveredSource) -> Result<(), String> {
    let path = &source.dir;
    let entry = fs::symlink_metadata(path)
        .map_err(|err| format!("{}: cannot stat: {err}", path.display()))?;
    if entry.file_type().is_symlink() {
        return Err(format!(
            "{}: is a symlink — refusing to use",
            path.display()
        ));
    }
    let resolved =
        fs::metadata(path).map_err(|err| format!("{}: cannot stat: {err}", path.display()))?;
    let held = source
        .dir_file
        .metadata()
        .map_err(|err| format!("{}: cannot stat: {err}", path.display()))?;
    if resolved.dev() != held.dev() || resolved.ino() != held.ino() {
        return Err(format!(
            "{}: resolves to a different directory than the one discovery opened — refusing to use",
            path.display()
        ));
    }
    Ok(())
}

/// Maps an `O_NOFOLLOW` open failure to the operator-facing rejection.
fn open_error(path: &Path, err: rustix::io::Errno) -> String {
    if err == rustix::io::Errno::LOOP {
        format!("{}: is a symlink — refusing to use", path.display())
    } else {
        format!("{}: cannot open: {err}", path.display())
    }
}

/// The per-file trust contract, evaluated on the open descriptor's metadata
/// so the checks describe the object the migrator will actually read.
fn check_stream_metadata(path: &Path, meta: &fs::Metadata, dir_uid: u32) -> Result<(), String> {
    if !meta.is_file() {
        return Err(format!("{}: is not a regular file", path.display()));
    }
    if meta.nlink() > 1 {
        return Err(format!(
            "{}: has {} hard links — refusing to use",
            path.display(),
            meta.nlink()
        ));
    }
    if meta.permissions().mode() & 0o002 != 0 {
        return Err(format!(
            "{}: is world-writable (mode {:o})",
            path.display(),
            meta.permissions().mode() & 0o777
        ));
    }
    if meta.uid() != dir_uid {
        return Err(format!(
            "{}: owned by uid {} but the directory is owned by uid {dir_uid}",
            path.display(),
            meta.uid()
        ));
    }
    Ok(())
}

/// Copies the validated database (and a frame-bearing `WAL` sidecar) into a
/// private directory through the held descriptors.
///
/// The sidecar is held to the same trust contract: its frames become import
/// input, so it is opened relative to the validated directory with
/// `O_NOFOLLOW` and checked before it is read. An empty sidecar carries no
/// frames and is treated as absent.
///
/// `SQLite` can checkpoint and truncate the sidecar, or rewrite the main
/// database, at any moment while the copy runs; a copy taken then would miss
/// committed rows. Both files' identities are therefore captured before the
/// copy and re-checked after it, and any change rejects the source even under
/// `--force`.
fn snapshot_sqlite(
    stream: &ValidatedFile,
    dir: &SourceDir,
    dir_uid: u32,
    file_name: &str,
) -> Result<SqliteSnapshot, String> {
    snapshot_sqlite_with(stream, dir, dir_uid, file_name, &mut || {})
}

#[allow(clippy::too_many_lines)]
fn snapshot_sqlite_with(
    stream: &ValidatedFile,
    dir: &SourceDir,
    dir_uid: u32,
    file_name: &str,
    between_copies: &mut dyn FnMut(),
) -> Result<SqliteSnapshot, String> {
    let path = stream.path.clone();
    let temp =
        tempfile::tempdir().map_err(|err| format!("{}: cannot snapshot: {err}", path.display()))?;
    let db = temp.path().join(file_name);
    let wal_name = OsString::from(format!("{file_name}-wal"));
    let wal_identity_before = dir
        .identity_now(&wal_name)
        .filter(|identity| identity.size > 0);

    copy_through(&stream.file, &db, &path)?;
    between_copies();
    let mut wal_identity = None;
    if let Some(wal) = dir.open_optional_stream(&wal_name, dir_uid)?
        && wal.identity.size > 0
    {
        wal_identity = Some(wal.identity.clone());
        copy_through(
            &wal.file,
            &temp.path().join(format!("{file_name}-wal")),
            &path,
        )?;
    }

    // The sidecar must be the same object it was when the capture started,
    // and must not move while its frames are copied. An absent sidecar that
    // grew during the capture means committed frames were missed.
    let main_now = dir.identity_now(OsStr::new(file_name));
    let wal_now = dir.identity_now(&wal_name);
    reject_capture_drift(
        &path,
        &format!("{file_name} main database"),
        Some(&stream.identity),
        main_now.as_ref(),
    )?;
    reject_capture_drift(
        &path,
        &format!("{file_name} WAL sidecar"),
        wal_identity_before.as_ref(),
        wal_identity.as_ref(),
    )?;
    reject_capture_drift(
        &path,
        &format!("{file_name} WAL sidecar"),
        wal_identity.as_ref(),
        wal_now.as_ref(),
    )?;

    Ok(SqliteSnapshot {
        _dir: temp,
        db,
        wal_identity,
    })
}

/// Rejects a source whose file changed between the start and the end of the
/// capture.
///
/// An expected `None` (an absent or empty sidecar) accepts only an absent or
/// zero-length entry afterwards: a sidecar that grew means frames committed
/// during the copy were missed.
fn reject_capture_drift(
    path: &Path,
    label: &str,
    expected: Option<&FileIdentity>,
    now: Option<&FileIdentity>,
) -> Result<(), String> {
    let unchanged = match (expected, now) {
        (None, None) => true,
        (None, Some(identity)) => identity.size == 0,
        (Some(expected), Some(now)) => expected == now,
        (Some(_), None) => false,
    };
    if unchanged {
        return Ok(());
    }
    Err(format!(
        "{}: {label} changed while it was being snapshotted; stop all v1 writers and retry",
        path.display()
    ))
}

/// Copies a descriptor's bytes into a fresh private file.
fn copy_through(source: &File, destination: &Path, display: &Path) -> Result<(), String> {
    // The duplicate shares the original's offset; rewinding it leaves the
    // validated descriptor's position untouched for any other reader.
    let mut reader = source
        .try_clone()
        .map_err(|err| format!("{}: cannot snapshot: {err}", display.display()))?;
    reader
        .seek(SeekFrom::Start(0))
        .map_err(|err| format!("{}: cannot snapshot: {err}", display.display()))?;
    let mut writer = OpenOptions::new()
        .write(true)
        .create_new(true)
        .open(destination)
        .and_then(|file| {
            file.set_permissions(fs::Permissions::from_mode(0o600))?;
            Ok(file)
        })
        .map_err(|err| format!("{}: cannot snapshot: {err}", display.display()))?;
    std::io::copy(&mut reader, &mut writer)
        .map_err(|err| format!("{}: cannot snapshot: {err}", display.display()))?;
    Ok(())
}

/// A private, read-only snapshot of one validated source database.
///
/// `SQLite` resolves (and opens) the pathname it is handed, so the import
/// cannot read the held descriptor directly. The snapshot is copied through
/// that descriptor into a private directory instead: it is exactly the bytes
/// that passed validation, and the copy's lifetime is the scan's.
#[derive(Debug)]
struct SqliteSnapshot {
    /// Private directory holding the copy; removed when dropped. The field
    /// is only held for that lifetime, never read.
    _dir: tempfile::TempDir,
    /// The copied main database.
    db: PathBuf,
    /// Identity of the `WAL` sidecar that was copied, when there was one.
    wal_identity: Option<FileIdentity>,
}

/// One source row, exactly as the source stored it.
///
/// `recorded_uid` is the `uid` column v1 wrote; it is evidence, never the
/// owner the destination row will carry.
#[derive(Debug, Clone)]
pub struct SourceRow {
    /// Event identifier (dedup key).
    pub event_id: String,
    /// Producer-defined event kind.
    pub event_type: String,
    /// Action category.
    pub category: String,
    /// `succeeded` or `failed`.
    pub result: String,
    /// UTC ISO-8601 timestamp.
    pub timestamp: String,
    /// Epoch seconds.
    pub timestamp_epoch: f64,
    /// Middleware trace identifier, when the revision has the column.
    pub trace_id: Option<String>,
    /// Producing process id.
    pub pid: i64,
    /// The `uid` v1 recorded (untrusted as an owner).
    pub recorded_uid: i64,
    /// Session correlation, when present.
    pub session_id: Option<String>,
    /// Run correlation, when present.
    pub run_id: Option<String>,
    /// Call correlation, when present.
    pub call_id: Option<String>,
    /// Tool-call correlation, when present.
    pub tool_call_id: Option<String>,
    /// Verdict, when present.
    pub verdict: Option<String>,
    /// The `details` JSON, verbatim.
    pub details: String,
}

/// Validates and scans one discovered source.
///
/// Every stream file is opened once with `O_NOFOLLOW` and checked through
/// the descriptor before anything is read; the `SQLite` stream is then
/// snapshotted through that same descriptor (see [`SqliteSnapshot`]), and
/// the `JSONL` descriptors are held for the recovery pass. What the import
/// reads is therefore the object that passed these checks, whatever the
/// source directory holds afterwards.
///
/// # Errors
///
/// Returns a [`RejectedSource`] carrying the first failed check. The
/// writer-grace rejection mentions `--force` so operators get the remedy in
/// the message.
///
/// `open_jsonl` is false for a `--sqlite-only` run: the `JSONL` streams are
/// then neither discovered nor opened, so a damaged log cannot reject a
/// source whose `SQLite` stream is the only intended input.
#[allow(clippy::too_many_lines)]
pub fn validate_and_scan(
    source: &DiscoveredSource,
    force: bool,
    writer_grace: u32,
    now_epoch: f64,
    open_jsonl: bool,
) -> Result<SourceScan, RejectedSource> {
    let reject = |reason: String| RejectedSource {
        dir: source.dir.clone(),
        reason,
    };

    // The directory must still be the object discovery opened: a pathname
    // swapped for a symlink, or an ancestor re-pointed at another tree, is
    // rejected before any stream is read. The retained descriptor is what the
    // streams are opened against, so even a successful check cannot be raced
    // into reading a different directory.
    confirm_discovered_dir(source).map_err(reject)?;
    let dir = SourceDir::from_discovered(source).map_err(reject)?;
    let current_uid = dir.owner_uid().map_err(reject)?;
    if current_uid != source.dir_uid {
        return Err(reject(format!(
            "directory owner changed since discovery (uid {current_uid}, expected {})",
            source.dir_uid
        )));
    }

    let db_name = stream_file_name(
        &stream_db_path_in(&source.dir, DEFAULT_SECURITY_STREAM)
            .map_err(|err| reject(format!("stream name: {err}")))?,
        &source.dir,
    )
    .map_err(reject)?;
    let jsonl_name = stream_file_name(
        &stream_log_path_in(&source.dir, DEFAULT_SECURITY_STREAM)
            .map_err(|err| reject(format!("stream name: {err}")))?,
        &source.dir,
    )
    .map_err(reject)?;

    let mut newest_mtime: Option<i64> = None;
    let mut sqlite: Option<SqliteScan> = None;
    let mut jsonl: Option<JsonlScan> = None;
    let mut db_stream: Option<ValidatedFile> = None;

    if dir.exists(&db_name) {
        let stream = dir.open_stream(&db_name, source.dir_uid).map_err(reject)?;
        newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(stream.identity.mtime));
        // v1 runs its store in WAL mode: a live writer commits to
        // `security-events.db-wal` while the main database's mtime only
        // moves at checkpoint, so the sidecar is often the only fresh write
        // evidence. The link itself is stat'ed, never followed.
        if let Some(wal) = dir.identity_now(&with_suffix(&db_name, "-wal")) {
            newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(wal.mtime));
        }
        db_stream = Some(stream);
    }

    let mut jsonl_streams: Option<Vec<ValidatedFile>> = None;
    // A `--sqlite-only` run never reads the `JSONL` streams, so an unusable
    // log (a symlink, a world-writable file, an unreadable backup) must not
    // reject the source: the advertised recovery mode has to keep working
    // precisely when the fail-open stream is damaged.
    if open_jsonl && dir.exists(&jsonl_name) {
        let main = dir
            .open_stream(&jsonl_name, source.dir_uid)
            .map_err(reject)?;
        newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(main.identity.mtime));
        let mut streams = vec![main];
        for backup in dir.backup_names(&jsonl_name) {
            let stream = dir.open_stream(&backup, source.dir_uid).map_err(reject)?;
            newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(stream.identity.mtime));
            streams.push(stream);
        }
        jsonl_streams = Some(streams);
    }

    let observability =
        scan_observability(source, &dir, &mut newest_mtime, open_jsonl).map_err(reject)?;

    if !force && let Some(mtime) = newest_mtime {
        // File mtimes in epoch seconds fit f64 exactly for any date this
        // filesystem can represent, so the cast is lossless in practice.
        #[allow(clippy::cast_precision_loss)]
        let age = (now_epoch - mtime as f64).max(0.0);
        if age < f64::from(writer_grace) {
            return Err(reject(format!(
                "stream modified {age:.0}s ago (grace {writer_grace}s); \
                 stop v1 writers or pass --force"
            )));
        }
    }

    if let Some(stream) = db_stream {
        let identity = stream.identity.clone();
        let path = stream.path.clone();
        let file_name = db_name.to_string_lossy().into_owned();
        let snapshot =
            snapshot_sqlite(&stream, &dir, source.dir_uid, &file_name).map_err(reject)?;
        let (user_version, rows) = scan_sqlite(&snapshot.db, &path).map_err(reject)?;
        sqlite = Some(SqliteScan {
            path,
            identity,
            wal_identity: snapshot.wal_identity.clone(),
            user_version,
            rows,
            snapshot,
        });
    }

    if let Some(mut streams) = jsonl_streams {
        let records = count_jsonl_records(&mut streams);
        let main = &streams[0];
        jsonl = Some(JsonlScan {
            path: main.path.clone(),
            backups: streams[1..]
                .iter()
                .map(|stream| stream.path.clone())
                .collect(),
            identity: main.identity.clone(),
            records,
            streams,
        });
    }

    Ok(SourceScan {
        dir: source.dir.clone(),
        owner_uid: source.owner_uid,
        admin_mapped: source.admin_mapped,
        dir_uid: source.dir_uid,
        sqlite,
        jsonl,
        observability,
    })
}

/// The single path component a stream helper produced inside the source
/// directory.
fn stream_file_name(path: &Path, dir: &Path) -> Result<OsString, String> {
    if path.parent() != Some(dir) {
        return Err("stream path escapes the source directory".to_owned());
    }
    path.file_name()
        .map(OsStr::to_os_string)
        .ok_or_else(|| "stream path has no file name".to_owned())
}

fn with_suffix(name: &OsStr, suffix: &str) -> OsString {
    let mut out = name.to_os_string();
    out.push(suffix);
    out
}

/// Validates and scans the observability streams of one source.
///
/// The same per-file trust checks and descriptor binding apply as to the
/// security-events streams: a source directory is only trusted after **all**
/// of its stream files survive them, and the import reads the objects these
/// checks validated. A `--sqlite-only` run passes `open_jsonl = false`, so a
/// damaged observability log cannot reject the source either.
#[allow(clippy::too_many_lines)]
fn scan_observability(
    source: &DiscoveredSource,
    dir: &SourceDir,
    newest_mtime: &mut Option<i64>,
    open_jsonl: bool,
) -> Result<Option<ObservabilityScan>, String> {
    let db_name = stream_file_name(
        &stream_db_path_in(&source.dir, "observability")
            .map_err(|err| format!("stream name: {err}"))?,
        &source.dir,
    )?;
    let jsonl_name = stream_file_name(
        &stream_log_path_in(&source.dir, "observability")
            .map_err(|err| format!("stream name: {err}"))?,
        &source.dir,
    )?;

    let mut sqlite = None;
    let mut jsonl = None;
    let mut db_stream: Option<ValidatedFile> = None;
    let mut jsonl_streams: Option<Vec<ValidatedFile>> = None;

    if dir.exists(&db_name) {
        let stream = dir.open_stream(&db_name, source.dir_uid)?;
        *newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(stream.identity.mtime));
        // The v1 observability writer shares the security store's WAL-mode
        // `SqliteStore`, so active commits land in `observability.db-wal`
        // while the main database's mtime only moves at checkpoint: fold the
        // sidecar into the writer-grace window the same way as the security
        // stream.
        if let Some(wal) = dir.identity_now(&with_suffix(&db_name, "-wal")) {
            *newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(wal.mtime));
        }
        db_stream = Some(stream);
    }

    if open_jsonl && dir.exists(&jsonl_name) {
        let main = dir.open_stream(&jsonl_name, source.dir_uid)?;
        *newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(main.identity.mtime));
        let mut streams = vec![main];
        for backup in dir.backup_names(&jsonl_name) {
            let stream = dir.open_stream(&backup, source.dir_uid)?;
            *newest_mtime = Some(newest_mtime.unwrap_or(i64::MIN).max(stream.identity.mtime));
            streams.push(stream);
        }
        jsonl_streams = Some(streams);
    }

    if let Some(stream) = db_stream {
        let identity = stream.identity.clone();
        let path = stream.path.clone();
        let file_name = db_name.to_string_lossy().into_owned();
        let snapshot = snapshot_sqlite(&stream, dir, source.dir_uid, &file_name)?;
        let (user_version, rows) = scan_observability_sqlite(&snapshot.db, &path)?;
        sqlite = Some(ObservabilitySqliteScan {
            path,
            identity,
            wal_identity: snapshot.wal_identity.clone(),
            user_version,
            rows,
            snapshot,
        });
    }

    if let Some(mut streams) = jsonl_streams {
        let records = count_jsonl_records(&mut streams);
        let main = &streams[0];
        jsonl = Some(JsonlScan {
            path: main.path.clone(),
            backups: streams[1..]
                .iter()
                .map(|stream| stream.path.clone())
                .collect(),
            identity: main.identity.clone(),
            records,
            streams,
        });
    }

    match (&sqlite, &jsonl) {
        (None, None) => Ok(None),
        _ => Ok(Some(ObservabilityScan { sqlite, jsonl })),
    }
}

/// Schema and row checks over the snapshot, reported against the source path.
fn scan_sqlite(copy: &Path, display: &Path) -> Result<(u32, u64), String> {
    let wrap = |err: rusqlite::Error| format!("{}: {err}", display.display());
    let connection = open_read_only(copy).map_err(wrap)?;
    let user_version: u32 = connection
        .query_row("PRAGMA user_version", [], |row| row.get(0))
        .map_err(wrap)?;
    if user_version > SECURITY_EVENTS_SQLITE_SCHEMA_VERSION {
        return Err(format!(
            "{}: schema revision {user_version} is newer than this migrator understands ({})",
            display.display(),
            SECURITY_EVENTS_SQLITE_SCHEMA_VERSION
        ));
    }
    let has_table: bool = connection
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND name='security_events')",
            [],
            |row| row.get(0),
        )
        .map_err(wrap)?;
    if !has_table {
        return Err(format!(
            "{}: no security_events table — not a v1 security-event store",
            display.display()
        ));
    }
    let columns = table_columns(&connection).map_err(wrap)?;
    for column in REQUIRED_COLUMNS {
        if !columns.contains(&(*column).to_owned()) {
            return Err(format!(
                "{}: security_events is missing required column '{column}'",
                display.display()
            ));
        }
    }
    let counted: i64 = connection
        .query_row("SELECT COUNT(*) FROM security_events", [], |row| row.get(0))
        .map_err(wrap)?;
    let rows = u64::try_from(counted).expect("COUNT(*) is never negative");
    Ok((user_version, rows))
}

/// Observability schema and row checks over the snapshot, reported against
/// the source path.
fn scan_observability_sqlite(copy: &Path, display: &Path) -> Result<(u32, u64), String> {
    let wrap = |err: rusqlite::Error| format!("{}: {err}", display.display());
    let connection = open_read_only(copy).map_err(wrap)?;
    let user_version: u32 = connection
        .query_row("PRAGMA user_version", [], |row| row.get(0))
        .map_err(wrap)?;
    if user_version > OBSERVABILITY_SQLITE_SCHEMA_VERSION {
        return Err(format!(
            "{}: schema revision {user_version} is newer than this migrator understands ({})",
            display.display(),
            OBSERVABILITY_SQLITE_SCHEMA_VERSION
        ));
    }
    let has_table: bool = connection
        .query_row(
            "SELECT EXISTS(SELECT 1 FROM sqlite_master WHERE type='table' AND \
             name='observability_events')",
            [],
            |row| row.get(0),
        )
        .map_err(wrap)?;
    if !has_table {
        return Err(format!(
            "{}: no observability_events table — not a v1 observability store",
            display.display()
        ));
    }
    let columns = observability_table_columns(&connection).map_err(wrap)?;
    for column in OBSERVABILITY_REQUIRED_COLUMNS {
        if !columns.contains(&(*column).to_owned()) {
            return Err(format!(
                "{}: observability_events is missing required column '{column}'",
                display.display()
            ));
        }
    }
    let counted: i64 = connection
        .query_row("SELECT COUNT(*) FROM observability_events", [], |row| {
            row.get(0)
        })
        .map_err(wrap)?;
    let rows = u64::try_from(counted).expect("COUNT(*) is never negative");
    Ok((user_version, rows))
}

fn observability_table_columns(connection: &Connection) -> Result<Vec<String>, rusqlite::Error> {
    let mut statement = connection.prepare("PRAGMA table_info(observability_events)")?;
    let names = statement
        .query_map([], |row| row.get::<_, String>(1))?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(names)
}

/// Opens a source database read-only.
///
/// # Errors
///
/// Propagates `rusqlite` open failures (corrupt file, locked, unreadable).
pub fn open_read_only(path: &Path) -> Result<Connection, rusqlite::Error> {
    Connection::open_with_flags(
        path,
        OpenFlags::SQLITE_OPEN_READ_ONLY | OpenFlags::SQLITE_OPEN_NO_MUTEX,
    )
}

fn table_columns(connection: &Connection) -> Result<Vec<String>, rusqlite::Error> {
    let mut statement = connection.prepare("PRAGMA table_info(security_events)")?;
    let names = statement
        .query_map([], |row| row.get::<_, String>(1))?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(names)
}

fn column_or_null(columns: &[String], name: &str) -> String {
    if columns.iter().any(|column| column == name) {
        name.to_owned()
    } else {
        format!("NULL AS {name}")
    }
}

/// Reads one batch of source rows after `last_rowid`, with each row's `rowid`
/// for paging.
///
/// Older revisions without the optional correlation columns yield `NULL`s, so
/// a rev-1 or rev-2 database migrates without being touched.
///
/// # Errors
///
/// Propagates `rusqlite` failures mid-batch.
pub fn read_batch(
    connection: &Connection,
    last_rowid: i64,
) -> Result<Vec<(i64, SourceRow)>, rusqlite::Error> {
    let columns = table_columns(connection)?;
    // Revision 3 added the `verdict` column and v1's schema migration
    // backfills it from `details` at upgrade time; a pre-revision-3 source
    // is derived the same way here so verdict-filtered queries keep seeing
    // migrated events.
    let has_verdict_column = columns.iter().any(|column| column == "verdict");
    let sql = format!(
        "SELECT rowid AS _source_rowid_, event_id, event_type, category, result, timestamp, \
         timestamp_epoch, {trace}, pid, uid, {session}, {run}, {call}, {tool}, {verdict}, \
         details FROM security_events WHERE rowid > ?1 ORDER BY rowid LIMIT {SOURCE_BATCH_SIZE}",
        trace = column_or_null(&columns, "trace_id"),
        session = column_or_null(&columns, "session_id"),
        run = column_or_null(&columns, "run_id"),
        call = column_or_null(&columns, "call_id"),
        tool = column_or_null(&columns, "tool_call_id"),
        verdict = column_or_null(&columns, "verdict"),
    );
    let mut statement = connection.prepare(&sql)?;
    let mapped = statement
        .query_map([last_rowid], |row| {
            let rowid: i64 = row.get("_source_rowid_")?;
            let details: String = row.get("details")?;
            let verdict = if has_verdict_column {
                row.get("verdict")?
            } else {
                verdict_from_details(&details)
            };
            let source_row = SourceRow {
                event_id: row.get("event_id")?,
                event_type: row.get("event_type")?,
                category: row.get("category")?,
                result: row.get("result")?,
                timestamp: row.get("timestamp")?,
                timestamp_epoch: row.get("timestamp_epoch")?,
                trace_id: row.get("trace_id")?,
                pid: row.get("pid")?,
                recorded_uid: row.get("uid")?,
                session_id: row.get("session_id")?,
                run_id: row.get("run_id")?,
                call_id: row.get("call_id")?,
                tool_call_id: row.get("tool_call_id")?,
                verdict,
                details,
            };
            Ok((rowid, source_row))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(mapped)
}

/// The verdict a pre-revision-3 source embedded in `details`, derived with
/// the same shape v1's `extract_verdict` uses: a top-level string first,
/// then `result.verdict`.
fn verdict_from_details(details: &str) -> Option<String> {
    let Ok(map) = serde_json::from_str::<serde_json::Map<String, serde_json::Value>>(details)
    else {
        return None;
    };
    asc_security_events::extract_verdict(&map)
}

/// Reads one batch of observability source rows after `last_rowid`, with each
/// row's `rowid` for paging.
///
/// Databases without the optional correlation columns yield `NULL`s, mirroring
/// the security-events reader.
///
/// # Errors
///
/// Propagates `rusqlite` failures mid-batch.
pub fn read_observability_batch(
    connection: &Connection,
    last_rowid: i64,
) -> Result<Vec<(i64, ObservabilitySourceRow)>, rusqlite::Error> {
    let columns = observability_table_columns(connection)?;
    let sql = format!(
        "SELECT rowid AS _source_rowid_, hook, observed_at, observed_at_epoch, session_id, \
         run_id, metrics_json, metadata_json, {call}, {tool} FROM observability_events \
         WHERE rowid > ?1 ORDER BY rowid LIMIT {SOURCE_BATCH_SIZE}",
        call = column_or_null(&columns, "call_id"),
        tool = column_or_null(&columns, "tool_call_id"),
    );
    let mut statement = connection.prepare(&sql)?;
    let mapped = statement
        .query_map([last_rowid], |row| {
            let rowid: i64 = row.get("_source_rowid_")?;
            let source_row = ObservabilitySourceRow {
                hook: row.get("hook")?,
                observed_at: row.get("observed_at")?,
                observed_at_epoch: row.get("observed_at_epoch")?,
                session_id: row.get("session_id")?,
                run_id: row.get("run_id")?,
                metrics_json: row.get("metrics_json")?,
                metadata_json: row.get("metadata_json")?,
                call_id: row.get("call_id")?,
                tool_call_id: row.get("tool_call_id")?,
            };
            Ok((rowid, source_row))
        })?
        .collect::<Result<Vec<_>, _>>()?;
    Ok(mapped)
}

/// Streams every `JSONL` record of a source, main log then backups.
///
/// Records are read from the descriptors opened and checked at scan time,
/// never from a fresh pathname open: a user controlling the source directory
/// cannot redirect the recovery pass after validation.
///
/// Malformed lines are reported instead of aborting: the `JSONL` stream is
/// recovery input and a crash-truncated tail must not stop the migration.
///
/// # Errors
///
/// Returns an error only when a held descriptor cannot be rewound.
pub fn for_each_jsonl_record<F>(scan: &JsonlScan, on_record: F) -> Result<(), String>
where
    F: FnMut(Result<asc_security_events::SecurityEvent, String>),
{
    for_each_jsonl_line(scan, on_record)
}

/// Streams every observability `JSONL` record of a source, main log then
/// backups (#6605 phase 5).
///
/// Each record is paired with its original line: the parsed form validates
/// the record, while the line keeps number spellings the parser would fold.
///
/// Malformed lines are reported instead of aborting, exactly like the
/// security-events recovery stream.
///
/// # Errors
///
/// Returns an error only when a held descriptor cannot be rewound.
pub fn for_each_observability_jsonl_record<F>(
    scan: &JsonlScan,
    mut on_record: F,
) -> Result<(), String>
where
    F: FnMut(Result<(String, asc_observability::ObservabilityRecord), String>),
{
    for_each_jsonl_parsed(
        scan,
        |line| {
            serde_json::from_str::<asc_observability::ObservabilityRecord>(line)
                .map(|record| (line.to_owned(), record))
                .map_err(|err| err.to_string())
        },
        &mut on_record,
    )
}

/// The line-walking core shared by both recovery streams, reading the held
/// validated descriptors.
fn for_each_jsonl_line<T, F>(scan: &JsonlScan, on_record: F) -> Result<(), String>
where
    T: serde::de::DeserializeOwned,
    F: FnMut(Result<T, String>),
{
    for_each_jsonl_parsed(
        scan,
        |line| serde_json::from_str(line).map_err(|err| err.to_string()),
        on_record,
    )
}

/// The line-walking core with an explicit line parser.
fn for_each_jsonl_parsed<T, P, F>(
    scan: &JsonlScan,
    mut parse: P,
    mut on_record: F,
) -> Result<(), String>
where
    P: FnMut(&str) -> Result<T, String>,
    F: FnMut(Result<T, String>),
{
    for stream in &scan.streams {
        // A duplicated descriptor shares the original's offset, so rewinding
        // the duplicate rewinds the shared position without needing mutable
        // access to the validated file itself.
        let mut file = stream
            .file
            .try_clone()
            .map_err(|err| format!("{}: cannot open: {err}", stream.path.display()))?;
        file.seek(SeekFrom::Start(0))
            .map_err(|err| format!("{}: cannot seek: {err}", stream.path.display()))?;
        for line in BufReader::new(file).lines() {
            let line = match line {
                Ok(line) => line,
                Err(err) => {
                    on_record(Err(format!("{}: read error: {err}", stream.path.display())));
                    continue;
                }
            };
            let trimmed = line.trim();
            if trimmed.is_empty() {
                continue;
            }
            match parse(trimmed) {
                Ok(record) => on_record(Ok(record)),
                Err(err) => on_record(Err(format!("{}: {err}", stream.path.display()))),
            }
        }
    }
    Ok(())
}

fn count_jsonl_records(streams: &mut [ValidatedFile]) -> u64 {
    let mut records = 0u64;
    for stream in streams {
        if stream.file.seek(SeekFrom::Start(0)).is_err() {
            continue;
        }
        for line in BufReader::new(&mut stream.file)
            .lines()
            .map_while(Result::ok)
        {
            if !line.trim().is_empty() {
                records += 1;
            }
        }
    }
    records
}

/// The v1 fallback directory name, re-exported for operators.
#[must_use]
pub fn fallback_dir_name() -> &'static str {
    FALLBACK_DIR_NAME
}

#[cfg(test)]
mod tests {
    use super::*;

    fn write_event_row(connection: &Connection, id: &str, epoch: f64) {
        connection
            .execute(
                "INSERT INTO security_events (event_id, event_type, category, result, timestamp, \
                 timestamp_epoch, trace_id, pid, uid, session_id, run_id, call_id, tool_call_id, \
                 verdict, details) VALUES (?1, 't', 'c', 'succeeded', '2026-01-01T00:00:00Z', ?2, \
                 '', 1, 1000, NULL, NULL, NULL, NULL, NULL, '{}')",
                rusqlite::params![id, epoch],
            )
            .unwrap();
    }

    fn full_schema(connection: &Connection) {
        connection
            .execute_batch(
                "CREATE TABLE security_events (event_id TEXT NOT NULL PRIMARY KEY, event_type TEXT \
             NOT NULL, category TEXT NOT NULL, result TEXT NOT NULL DEFAULT 'succeeded', \
             timestamp TEXT NOT NULL, timestamp_epoch FLOAT NOT NULL, trace_id TEXT NOT NULL \
             DEFAULT '', pid INTEGER NOT NULL, uid INTEGER NOT NULL, session_id TEXT, run_id \
             TEXT, call_id TEXT, tool_call_id TEXT, verdict TEXT, details TEXT NOT NULL)",
            )
            .unwrap();
    }

    #[test]
    fn read_batch_adapts_to_a_table_without_the_correlation_columns() {
        let temp = tempfile::tempdir().unwrap();
        let connection = Connection::open(temp.path().join("old.db")).unwrap();
        connection
            .execute_batch(
                "CREATE TABLE security_events (event_id TEXT NOT NULL PRIMARY KEY, event_type TEXT \
             NOT NULL, category TEXT NOT NULL, result TEXT NOT NULL, timestamp TEXT NOT NULL, \
             timestamp_epoch FLOAT NOT NULL, trace_id TEXT NOT NULL DEFAULT '', pid INTEGER \
             NOT NULL, uid INTEGER NOT NULL, details TEXT NOT NULL)",
            )
            .unwrap();
        connection
            .execute(
                "INSERT INTO security_events (event_id, event_type, category, result, timestamp, \
                 timestamp_epoch, trace_id, pid, uid, details) VALUES ('rev2-event', 't', 'c', \
                 'succeeded', '2026-01-01T00:00:00Z', 1.0, '', 1, 1000, '{}')",
                [],
            )
            .unwrap();

        let rows = read_batch(&connection, 0).unwrap();
        assert_eq!(rows.len(), 1);
        assert_eq!(rows[0].1.event_id, "rev2-event");
        assert_eq!(rows[0].1.session_id, None);
        assert_eq!(rows[0].1.verdict, None);
        assert_eq!(rows[0].1.recorded_uid, 1000);
    }

    #[test]
    fn read_batch_pages_by_rowid() {
        let temp = tempfile::tempdir().unwrap();
        let connection = Connection::open(temp.path().join("paged.db")).unwrap();
        full_schema(&connection);
        for index in 0..3 {
            write_event_row(&connection, &format!("e{index}"), 1.0);
        }
        let first = read_batch(&connection, 0).unwrap();
        assert_eq!(first.len(), 3);
        assert!(read_batch(&connection, 3).unwrap().is_empty());
    }

    #[test]
    fn a_future_schema_version_is_reported() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("future.db");
        let connection = Connection::open(&path).unwrap();
        full_schema(&connection);
        connection
            .pragma_update(
                None,
                "user_version",
                SECURITY_EVENTS_SQLITE_SCHEMA_VERSION + 1,
            )
            .unwrap();
        drop(connection);

        let err = scan_sqlite(&path, &path).expect_err("future revision must be rejected");
        assert!(err.contains("newer than this migrator"));
    }

    #[test]
    fn backup_names_are_sorted_and_suffix_checked() {
        let temp = tempfile::tempdir().unwrap();
        fs::write(temp.path().join("security-events.jsonl"), "{}\n").unwrap();
        fs::write(
            temp.path()
                .join("security-events.jsonl.20260101-000000.000"),
            "{}\n",
        )
        .unwrap();
        fs::write(
            temp.path()
                .join("security-events.jsonl.20260102-000000.000"),
            "{}\n",
        )
        .unwrap();
        fs::write(
            temp.path().join("security-events.jsonl.not-a-stamp"),
            "{}\n",
        )
        .unwrap();

        let dir = SourceDir::open(temp.path()).unwrap();
        let backups = dir.backup_names(OsStr::new("security-events.jsonl"));
        assert_eq!(backups.len(), 2, "only rotation-stamped files count");
        assert!(backups[0].to_string_lossy().contains("20260101-000000.000"));
    }

    #[test]
    fn a_source_that_grows_mid_capture_is_rejected() {
        use std::io::Write as _;

        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("security-events.db");
        {
            let connection = Connection::open(&path).unwrap();
            full_schema(&connection);
            write_event_row(&connection, "e0", 1.0);
        }
        let uid = fs::metadata(temp.path()).unwrap().uid();
        let dir = SourceDir::open(temp.path()).unwrap();
        let stream = dir
            .open_stream(OsStr::new("security-events.db"), uid)
            .unwrap();

        let err = snapshot_sqlite_with(&stream, &dir, uid, "security-events.db", &mut || {
            let mut file = OpenOptions::new().append(true).open(&path).unwrap();
            file.write_all(b"a committed frame the copy missed")
                .unwrap();
        })
        .expect_err("a database that changes mid-capture must be rejected");
        assert!(
            err.contains("changed while it was being snapshotted"),
            "unexpected rejection: {err}"
        );
    }
}
