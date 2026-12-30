//! Rotation-aware, cross-process-safe `JSONL` append writer.
//!
//! Migrated from v1 `security_events/writer.py`. Four properties are load
//! bearing and were taken from the v1 source rather than from prose:
//!
//! * The rotation predicate is `size + line_bytes >= max_bytes`, i.e. it
//!   rotates on *reaching* the limit, not on exceeding it.
//! * Backup pruning sorts candidates by **mtime**, not by name.
//! * The advisory lock lives in a dedicated `<name>.lock` file, and the log
//!   file is reopened by path inside the critical section so no stale fd can
//!   reference a recycled inode.
//! * A failure to take the lock does **not** fail the write: v1 falls through
//!   and writes unlocked, accepting a small race.
//! * The append open never follows a symlink and never blocks on a FIFO: a
//!   legitimate stream or lock file is always a regular file, so any other
//!   entry at that path is refused rather than used. Parent directories are
//!   traversed one component at a time through `openat` with `O_NOFOLLOW`, so a
//!   link planted above the log refuses the write instead of redirecting it.

use std::ffi::{OsStr, OsString};
use std::fs::File;
use std::io::Write;
use std::os::unix::fs::{FileExt, MetadataExt};
use std::panic::{AssertUnwindSafe, catch_unwind};
use std::path::{Component, Path, PathBuf};
use std::sync::{Arc, Mutex};

use chrono::Utc;
use rustix::fs::{AtFlags, Dir, FlockOperation, Mode, OFlags, flock, openat};
use rustix::io::Errno;
use serde::Serialize;

use crate::error::EventLogError;

/// Default maximum log file size before rotation (100 MB).
pub const DEFAULT_MAX_BYTES: u64 = 100 * 1024 * 1024;

/// Default number of rotated files to keep.
pub const DEFAULT_BACKUP_COUNT: usize = 10;

/// Default diagnostic prefix used by the security-events stream.
pub const DEFAULT_ERROR_PREFIX: &str = "[security_events]";

/// Owner-only mode enforced on data files and their lock files.
///
/// Local streams can contain request/result evidence, so the mode is applied
/// independently of the caller's umask. Expressed with `rustix` flags, so no
/// numeric cast is needed on platforms where the raw mode type is not `u32`.
const PRIVATE_MODE: Mode = Mode::RUSR.union(Mode::WUSR);

/// Mask covering the permission and set-id bits, i.e. `0o7777`.
const PERMISSION_BITS: Mode = Mode::RWXU
    .union(Mode::RWXG)
    .union(Mode::RWXO)
    .union(Mode::SUID)
    .union(Mode::SGID)
    .union(Mode::SVTX);

/// Mode used when creating a parent directory.
const PRIVATE_DIR_MODE: Mode = Mode::RUSR.union(Mode::WUSR).union(Mode::XUSR);

/// Upper bound on the rotation collision counter, matching v1 `range(1, 1000)`.
const MAX_COLLISION_SEQ: u32 = 1000;

/// Callback invoked for swallowed writer failures.
pub type ErrorHandler = Box<dyn Fn(&EventLogError) + Send + Sync>;

/// Returns whether `suffix` is a rotation suffix this writer produced.
///
/// Equivalent to v1 `_BACKUP_SUFFIX_RE`, i.e. `^\d{8}-\d{6}\.\d{3}(\.\d+)?$`,
/// hand-rolled so the crate needs no regex dependency.
#[must_use]
pub fn is_backup_suffix(suffix: &str) -> bool {
    let mut parts = suffix.split('.');
    let Some(stamp) = parts.next() else {
        return false;
    };
    let Some((date, time)) = stamp.split_once('-') else {
        return false;
    };
    if !is_digits(date, 8) || !is_digits(time, 6) {
        return false;
    }
    let Some(millis) = parts.next() else {
        return false;
    };
    if !is_digits(millis, 3) {
        return false;
    }
    match parts.next() {
        None => true,
        Some(counter) => {
            !counter.is_empty()
                && counter.bytes().all(|b| b.is_ascii_digit())
                && parts.next().is_none()
        }
    }
}

fn is_digits(value: &str, expected_len: usize) -> bool {
    value.len() == expected_len && value.bytes().all(|b| b.is_ascii_digit())
}

#[derive(Debug, Default)]
struct WriterState {
    /// Verified parent directory, kept so later opens stay anchored to the
    /// directory that was validated rather than re-resolving the pathname.
    parent_dir: Option<Arc<File>>,
    retained_backups_secured: bool,
}

/// Appends JSON-serializable records to a `JSONL` file.
///
/// * **Thread-safe** — every write is serialized by a mutex, as v1 serializes
///   with a `threading.Lock`.
/// * **Auto-rotation** — rotates once the pending line would reach
///   `max_bytes`, keeping up to `backup_count` backups.
/// * **Cross-process safe** — a dedicated advisory lock file serializes
///   rotation *and* the subsequent write.
/// * **Fire-and-forget** — [`JsonlEventWriter::write`] swallows every failure;
///   [`JsonlEventWriter::write_or_raise`] surfaces them.
pub struct JsonlEventWriter {
    path: PathBuf,
    max_bytes: u64,
    backup_count: usize,
    error_prefix: String,
    on_error: Option<ErrorHandler>,
    state: Mutex<WriterState>,
}

impl std::fmt::Debug for JsonlEventWriter {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.debug_struct("JsonlEventWriter")
            .field("path", &self.path)
            .field("max_bytes", &self.max_bytes)
            .field("backup_count", &self.backup_count)
            .field("error_prefix", &self.error_prefix)
            .field("has_error_handler", &self.on_error.is_some())
            .field("state", &self.state)
            .finish()
    }
}

impl JsonlEventWriter {
    /// Creates a writer for `path` with the v1 default limits.
    #[must_use]
    pub fn new(path: impl Into<PathBuf>) -> Self {
        Self {
            path: path.into(),
            max_bytes: DEFAULT_MAX_BYTES,
            backup_count: DEFAULT_BACKUP_COUNT,
            error_prefix: DEFAULT_ERROR_PREFIX.to_owned(),
            on_error: None,
            state: Mutex::new(WriterState::default()),
        }
    }

    /// Overrides the rotation threshold.
    #[must_use]
    pub fn with_max_bytes(mut self, max_bytes: u64) -> Self {
        self.max_bytes = max_bytes;
        self
    }

    /// Overrides how many rotated backups are retained.
    #[must_use]
    pub fn with_backup_count(mut self, backup_count: usize) -> Self {
        self.backup_count = backup_count;
        self
    }

    /// Overrides the diagnostic prefix.
    #[must_use]
    pub fn with_error_prefix(mut self, error_prefix: impl Into<String>) -> Self {
        self.error_prefix = error_prefix.into();
        self
    }

    /// Installs a callback for failures swallowed by
    /// [`JsonlEventWriter::write`].
    ///
    /// Rotation and retention failures are reported after the append attempt
    /// releases both writer locks, so the callback can probe the same writer.
    /// The callback is never allowed to affect the write outcome, matching v1
    /// `_notify_error`, which wraps the callback in its own `try/except`.
    #[must_use]
    pub fn with_error_handler(mut self, handler: ErrorHandler) -> Self {
        self.on_error = Some(handler);
        self
    }

    /// Returns the log path.
    #[must_use]
    pub fn path(&self) -> &Path {
        &self.path
    }

    /// Returns the diagnostic prefix.
    #[must_use]
    pub fn error_prefix(&self) -> &str {
        &self.error_prefix
    }

    /// Returns the rotation threshold in bytes.
    #[must_use]
    pub const fn max_bytes(&self) -> u64 {
        self.max_bytes
    }

    /// Returns the retained backup count.
    #[must_use]
    pub const fn backup_count(&self) -> usize {
        self.backup_count
    }

    /// Returns the advisory lock path used to serialize writes.
    #[must_use]
    pub fn lock_path(&self) -> PathBuf {
        let mut name = self
            .path
            .file_name()
            .map(std::ffi::OsStr::to_os_string)
            .unwrap_or_default();
        name.push(".lock");
        self.path.with_file_name(name)
    }

    /// Appends `record` as one `JSONL` line, swallowing every failure.
    ///
    /// Safe to call from any thread and never panics or returns an error, so
    /// logging can never disrupt the caller.
    pub fn write<T: Serialize + ?Sized>(&self, record: &T) {
        if let Err(err) = self.write_or_raise(record) {
            self.notify_error(&err);
        }
    }

    /// Appends `record` as one `JSONL` line, surfacing failures.
    ///
    /// # Errors
    ///
    /// Returns [`EventLogError::Serialize`] if the record cannot be rendered,
    /// or [`EventLogError::Io`] if the log could not be opened or extended.
    pub fn write_or_raise<T: Serialize + ?Sized>(&self, record: &T) -> Result<(), EventLogError> {
        let mut line = serde_json::to_string(record)?;
        line.push('\n');
        let line_bytes = line.len() as u64;

        let mut warnings = Vec::new();
        let result = {
            let mut state = self
                .state
                .lock()
                .unwrap_or_else(std::sync::PoisonError::into_inner);
            self.write_under_flock(&mut state, &line, line_bytes, &mut warnings)
        };
        // A handler may re-enter this writer. Deliver all diagnostics outside
        // the mutex and flock, even when reopening or appending also failed.
        for warning in &warnings {
            self.notify_error(warning);
        }
        result
    }

    /// Creates and opens the target without appending a synthetic record.
    ///
    /// # Errors
    ///
    /// Returns an I/O error when the parent directory or private target file
    /// cannot be prepared.
    pub fn probe(&self) -> Result<(), EventLogError> {
        let mut state = self
            .state
            .lock()
            .unwrap_or_else(std::sync::PoisonError::into_inner);
        let parent = self.verified_parent(&mut state)?;
        let name = self.log_file_name()?;
        drop(open_private_append(&parent, name, &self.path)?);
        Ok(())
    }

    fn notify_error(&self, err: &EventLogError) {
        if let Some(handler) = &self.on_error {
            // Error reporting is secondary to the write path. Match v1's nested
            // `try/except`: a faulty callback cannot turn best-effort logging
            // into a business-operation failure.
            let _ = catch_unwind(AssertUnwindSafe(|| handler(err)));
        }
    }

    fn write_under_flock(
        &self,
        state: &mut WriterState,
        line: &str,
        line_bytes: u64,
        warnings: &mut Vec<EventLogError>,
    ) -> Result<(), EventLogError> {
        // Resolving and creating the parent is a hard requirement: a symlinked
        // ancestor must fail the write, not silently fall back to another path.
        let parent = self.verified_parent(state)?;
        let name = self.log_file_name()?;

        // Taking the lock is best effort: v1 falls through to an unlocked write
        // when the lock file cannot be opened or locked.
        let lock = self.acquire_lock(&parent, name);

        self.secure_retained_backups_once(state, &parent);

        let mut file = open_private_append(&parent, name, &self.path)?;

        let mut needs_separator = self.needs_line_separator(&file, &parent, name)?;
        if self.needs_rotation(&file, line_bytes + u64::from(needs_separator))? {
            drop(file);
            self.rotate(&parent, name, warnings);
            file = open_private_append(&parent, name, &self.path)?;
            needs_separator = self.needs_line_separator(&file, &parent, name)?;
        }

        let result = (if needs_separator {
            file.write_all(b"\n")
        } else {
            Ok(())
        })
        .and_then(|()| file.write_all(line.as_bytes()))
        .and_then(|()| file.flush())
        .map_err(|err| EventLogError::io("append to", &self.path, err));

        drop(file);
        if let Some(lock) = lock {
            // Closing the descriptor releases the flock; unlock explicitly so
            // the ordering matches v1.
            let _ = flock(&lock, FlockOperation::Unlock);
        }
        result
    }

    // Checks the append target without changing its write-only descriptor.
    fn needs_line_separator(
        &self,
        file: &File,
        parent: &File,
        name: &OsStr,
    ) -> Result<bool, EventLogError> {
        let metadata = file
            .metadata()
            .map_err(|err| EventLogError::io("stat", &self.path, err))?;
        if !metadata.is_file() {
            return Err(EventLogError::io(
                "check record boundary",
                &self.path,
                std::io::Error::other("log file is not a regular file"),
            ));
        }
        if metadata.len() == 0 {
            return Ok(false);
        }
        // open_private_append has already restored owner read permission. Do
        // not block on a replacement FIFO or follow a replacement link; verify
        // identity before reading.
        let flags = OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK;
        let reader =
            File::from(openat(parent, name, flags, Mode::empty()).map_err(|err| {
                EventLogError::io("open record boundary", &self.path, err.into())
            })?);
        let read_metadata = reader
            .metadata()
            .map_err(|err| EventLogError::io("stat record boundary", &self.path, err))?;
        if !read_metadata.is_file()
            || metadata.dev() != read_metadata.dev()
            || metadata.ino() != read_metadata.ino()
        {
            return Err(EventLogError::io(
                "check record boundary",
                &self.path,
                std::io::Error::other("log file changed while checking its record boundary"),
            ));
        }
        let mut last_byte = [0];
        reader
            .read_exact_at(&mut last_byte, metadata.len() - 1)
            .map_err(|err| EventLogError::io("read record boundary", &self.path, err))?;
        Ok(last_byte[0] != b'\n')
    }

    fn acquire_lock(&self, parent: &File, name: &OsStr) -> Option<File> {
        let lock_name = lock_file_name(name);
        let lock_file = open_private_append(parent, &lock_name, &self.lock_path()).ok()?;
        flock(&lock_file, FlockOperation::LockExclusive).ok()?;
        Some(lock_file)
    }

    fn log_file_name(&self) -> Result<&OsStr, EventLogError> {
        self.path.file_name().ok_or_else(|| {
            EventLogError::io(
                "open",
                &self.path,
                std::io::Error::new(
                    std::io::ErrorKind::InvalidInput,
                    "log path has no file name",
                ),
            )
        })
    }

    /// Returns the verified parent directory, creating it component by
    /// component without following symlinks.
    ///
    /// The handle is cached so later opens and rotation stay on the directory
    /// that passed the check even if a path component is replaced.
    fn verified_parent(&self, state: &mut WriterState) -> Result<Arc<File>, EventLogError> {
        if let Some(parent) = &state.parent_dir {
            return Ok(Arc::clone(parent));
        }
        let parent = Arc::new(open_parent_dir(&self.path)?);
        state.parent_dir = Some(Arc::clone(&parent));
        Ok(parent)
    }

    /// Tightens backups left behind by older releases, once per writer.
    fn secure_retained_backups_once(&self, state: &mut WriterState, parent: &File) {
        if state.retained_backups_secured {
            return;
        }
        state.retained_backups_secured = true;

        for name in self.backup_names(parent) {
            tighten_retained_backup(parent, &name);
        }
    }

    /// Returns whether appending would reach the size limit.
    ///
    /// v1 uses `>=`, so a line landing exactly on `max_bytes` rotates first.
    fn needs_rotation(&self, file: &File, additional_bytes: u64) -> Result<bool, EventLogError> {
        let size = file
            .metadata()
            .map(|meta| meta.len())
            .map_err(|err| EventLogError::io("stat", &self.path, err))?;
        Ok(size + additional_bytes >= self.max_bytes)
    }

    /// Returns the names that match this writer's rotation suffix pattern.
    fn backup_names(&self, parent: &File) -> Vec<OsString> {
        let Some(base_name) = self.log_file_name().ok().and_then(OsStr::to_str) else {
            return Vec::new();
        };
        let prefix = format!("{base_name}.");

        let Some(mut entries) = readable_dir(parent).and_then(|dir| Dir::read_from(&dir).ok())
        else {
            return Vec::new();
        };
        let mut names = Vec::new();
        while let Some(entry) = entries.read() {
            let Ok(entry) = entry else {
                continue;
            };
            let Ok(name) = entry.file_name().to_str() else {
                continue;
            };
            if name.strip_prefix(&prefix).is_some_and(is_backup_suffix) {
                names.push(OsString::from(name));
            }
        }
        names
    }

    /// Renames the log aside with a millisecond-precision UTC suffix.
    fn rotate(&self, parent: &File, name: &OsStr, warnings: &mut Vec<EventLogError>) {
        let Some(base_name) = name.to_str() else {
            return;
        };

        let timestamp = Utc::now().format("%Y%m%d-%H%M%S%.3f").to_string();
        let mut backup_name = OsString::from(format!("{base_name}.{timestamp}"));

        // Guard against timestamp collisions. v1 keeps the colliding path when
        // all 999 counters are taken, so the rename overwrites; preserved here.
        if entry_exists(parent, &backup_name) {
            for seq in 1..MAX_COLLISION_SEQ {
                let candidate = OsString::from(format!("{base_name}.{timestamp}.{seq}"));
                if !entry_exists(parent, &candidate) {
                    backup_name = candidate;
                    break;
                }
            }
        }

        if let Err(err) = rustix::fs::renameat(parent, name, parent, &backup_name) {
            // v1 reports the failed rotation and keeps writing to the current
            // file; dropping the diagnostic would hide a log that stopped
            // rotating and is now growing without bound.
            warnings.push(EventLogError::io("rotate", &self.path, err.into()));
            return;
        }

        self.cleanup_old_backups(parent, warnings);
    }

    /// Removes the oldest backups once the retained count is exceeded.
    ///
    /// Ordering is by mtime, matching v1 `_cleanup_old_backups`.
    fn cleanup_old_backups(&self, parent: &File, warnings: &mut Vec<EventLogError>) {
        // Classify by metadata only: a regular backup the writer cannot read is
        // still a retained file it can unlink, and skipping it would silently
        // exceed the configured count. `SYMLINK_NOFOLLOW` keeps the type policy.
        let mut backups: Vec<(OsString, std::time::SystemTime)> = self
            .backup_names(parent)
            .into_iter()
            .filter_map(|name| {
                let stat = rustix::fs::statat(parent, &name, AtFlags::SYMLINK_NOFOLLOW).ok()?;
                if rustix::fs::FileType::from_raw_mode(stat.st_mode)
                    != rustix::fs::FileType::RegularFile
                {
                    return None;
                }
                let secs = u64::try_from(stat.st_mtime).unwrap_or(0);
                let nanos = u32::try_from(stat.st_mtime_nsec)
                    .unwrap_or(0)
                    .min(999_999_999);
                Some((
                    name,
                    std::time::UNIX_EPOCH + std::time::Duration::new(secs, nanos),
                ))
            })
            .collect();

        backups.sort_by_key(|(_, modified)| *modified);

        while backups.len() > self.backup_count {
            let (oldest, _) = backups.remove(0);
            if let Err(err) = rustix::fs::unlinkat(parent, &oldest, AtFlags::empty()) {
                // Same reason as the failed rename: v1 reports it, and a
                // backup that cannot be removed means retention silently
                // stopped bounding the directory.
                warnings.push(EventLogError::io(
                    "remove backup",
                    &self.path.with_file_name(&oldest),
                    err.into(),
                ));
            }
        }
    }
}

/// Returns whether `name` exists in `parent`, without following a link.
fn entry_exists(parent: &File, name: &OsStr) -> bool {
    rustix::fs::statat(parent, name, AtFlags::SYMLINK_NOFOLLOW).is_ok()
}

/// Best-effort tighten of one recognized backup, without following links.
fn tighten_retained_backup(parent: &File, name: &OsStr) {
    let flags = OFlags::RDONLY | OFlags::CLOEXEC | OFlags::NOFOLLOW | OFlags::NONBLOCK;
    let Ok(file) = openat(parent, name, flags, Mode::empty()) else {
        return;
    };
    let Ok(stat) = rustix::fs::fstat(&file) else {
        return;
    };
    if rustix::fs::FileType::from_raw_mode(stat.st_mode) != rustix::fs::FileType::RegularFile {
        return;
    }
    if Mode::from_raw_mode(stat.st_mode).intersection(PERMISSION_BITS) != PRIVATE_MODE {
        let _ = rustix::fs::fchmod(&file, PRIVATE_MODE);
    }
}

/// Opens a file in `parent` for append, enforcing mode `0o600`.
///
/// The creation mode prevents a new file from starting with broader
/// permissions; the follow-up `fchmod` tightens files created by older
/// releases and restores owner access under an unusually strict umask.
///
/// The open is relative to the already verified directory handle, so it cannot
/// be redirected by replacing a path component. It also rejects a symlink
/// (`ELOOP`) instead of following it. `NONBLOCK` makes a reader-less FIFO fail
/// at open with `ENXIO` instead of blocking the writer forever, and the `fstat`
/// check refuses any remaining non-regular entry. A legitimate stream file is
/// always a regular file, so nothing supported loses access.
fn open_private_append(parent: &File, name: &OsStr, path: &Path) -> Result<File, EventLogError> {
    let flags = OFlags::WRONLY
        | OFlags::APPEND
        | OFlags::CREATE
        | OFlags::CLOEXEC
        | OFlags::NOFOLLOW
        | OFlags::NONBLOCK;
    let fd = match openat(parent, name, flags, PRIVATE_MODE) {
        Ok(fd) => fd,
        Err(errno) if errno == Errno::LOOP => return Err(symlink_refusal(path)),
        Err(errno) => return Err(EventLogError::io("open", path, errno.into())),
    };
    let file = File::from(fd);

    let stat =
        rustix::fs::fstat(&file).map_err(|err| EventLogError::io("stat", path, err.into()))?;
    if rustix::fs::FileType::from_raw_mode(stat.st_mode) != rustix::fs::FileType::RegularFile {
        return Err(EventLogError::io(
            "open",
            path,
            std::io::Error::other(format!(
                "{} is not a regular file — refusing to append",
                path.display()
            )),
        ));
    }
    if Mode::from_raw_mode(stat.st_mode).intersection(PERMISSION_BITS) != PRIVATE_MODE {
        rustix::fs::fchmod(&file, PRIVATE_MODE)
            .map_err(|err| EventLogError::io("chmod", path, err.into()))?;
    }
    Ok(file)
}

/// Opens the log's parent directory, creating missing components.
///
/// Every component is opened relative to its parent descriptor with
/// `O_NOFOLLOW | O_DIRECTORY`, so a symlinked ancestor — not just a symlinked
/// final component — refuses the operation instead of redirecting it. The
/// returned handle anchors all later opens, renames and unlinks to the
/// directory that was verified.
///
/// Traversal only needs search permission on each ancestor. On Linux the
/// descriptors use `O_PATH`, so a path under a search-only directory stays
/// writable instead of failing the open with `EACCES`.
fn open_parent_dir(path: &Path) -> Result<File, EventLogError> {
    let absolute;
    let resolved = if path.is_absolute() {
        path
    } else {
        absolute = std::env::current_dir()
            .map_err(|err| EventLogError::io("resolve", path, err))?
            .join(path);
        &absolute
    };
    let parent = resolved.parent().unwrap_or_else(|| Path::new("/"));

    let root_flags = search_dir_flags();
    let mut dir = File::from(
        rustix::fs::open("/", root_flags, Mode::empty())
            .map_err(|err| EventLogError::io("open directory", path, err.into()))?,
    );

    for component in parent.components() {
        dir = match component {
            Component::RootDir | Component::CurDir | Component::Prefix(_) => dir,
            Component::ParentDir => open_subdir(&dir, OsStr::new(".."), path, false)?,
            Component::Normal(name) => open_subdir(&dir, name, path, true)?,
        };
    }
    Ok(dir)
}

/// Opens one directory component relative to `parent`, creating it when asked.
fn open_subdir(
    parent: &File,
    name: &OsStr,
    path: &Path,
    create: bool,
) -> Result<File, EventLogError> {
    let flags = search_dir_flags();
    match openat(parent, name, flags, Mode::empty()) {
        Ok(fd) => Ok(File::from(fd)),
        Err(errno) if errno == Errno::NOENT && create => {
            match rustix::fs::mkdirat(parent, name, PRIVATE_DIR_MODE) {
                Ok(()) => {}
                // A dangling symlink reports `ENOENT` above and `EEXIST` here;
                // refuse it instead of retrying the open.
                Err(errno) if errno == Errno::EXIST => {
                    if entry_is_symlink(parent, name) {
                        return Err(parent_symlink_refusal(path));
                    }
                }
                Err(errno) => return Err(parent_dir_error(parent, name, path, errno)),
            }
            openat(parent, name, flags, Mode::empty())
                .map(File::from)
                .map_err(|errno| parent_dir_error(parent, name, path, errno))
        }
        Err(errno) => Err(parent_dir_error(parent, name, path, errno)),
    }
}

fn entry_is_symlink(parent: &File, name: &OsStr) -> bool {
    rustix::fs::statat(parent, name, AtFlags::SYMLINK_NOFOLLOW)
        .is_ok_and(|stat| rustix::fs::FileType::from_raw_mode(stat.st_mode).is_symlink())
}

/// Flags for a verified directory descriptor that only needs search access.
///
/// Linux `O_PATH` lets a descriptor act as the base of
/// `openat`/`renameat`/`unlinkat` without read permission on the directory
/// itself. Platforms without it fall back to `O_RDONLY`, which is why the
/// search-only regression is Linux-gated. A directory listing still needs
/// `R_OK`, so `backup_names` opens the directory separately instead of
/// widening the traversal requirement.
fn search_dir_flags() -> OFlags {
    #[cfg(any(target_os = "linux", target_os = "android"))]
    let flags = OFlags::PATH;
    #[cfg(not(any(target_os = "linux", target_os = "android")))]
    let flags = OFlags::RDONLY;
    flags | OFlags::DIRECTORY | OFlags::CLOEXEC | OFlags::NOFOLLOW
}

/// Reopens the verified parent for a directory listing.
///
/// The verified handle may have been opened search-only, and reading a
/// directory listing additionally needs read permission on that directory.
/// Failing to get it is not an append error: only backup retention and
/// tightening are affected, and both are best effort.
fn readable_dir(parent: &File) -> Option<File> {
    let flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC | OFlags::NOFOLLOW;
    openat(parent, OsStr::new("."), flags, Mode::empty())
        .ok()
        .map(File::from)
}

fn parent_symlink_refusal(path: &Path) -> EventLogError {
    EventLogError::io(
        "open directory",
        path,
        std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            format!(
                "{} has a symlinked parent — refusing to use",
                path.display()
            ),
        ),
    )
}

fn parent_dir_error(parent: &File, name: &OsStr, path: &Path, errno: Errno) -> EventLogError {
    // Linux reports `ELOOP` for an `O_NOFOLLOW` symlink; some libc platforms
    // report `ENOTDIR` when `O_DIRECTORY` is combined with it.
    if errno == Errno::LOOP || (errno == Errno::NOTDIR && entry_is_symlink(parent, name)) {
        return parent_symlink_refusal(path);
    }
    if errno == Errno::NOTDIR {
        return EventLogError::io(
            "open directory",
            path,
            std::io::Error::new(
                std::io::ErrorKind::InvalidInput,
                format!(
                    "{} has a non-directory parent — refusing to use",
                    path.display()
                ),
            ),
        );
    }
    EventLogError::io("open directory", path, errno.into())
}

fn symlink_refusal(path: &Path) -> EventLogError {
    EventLogError::io(
        "open",
        path,
        std::io::Error::new(
            std::io::ErrorKind::InvalidInput,
            format!("{} is a symlink — refusing to use", path.display()),
        ),
    )
}

fn lock_file_name(name: &OsStr) -> OsString {
    let mut lock_name = name.to_os_string();
    lock_name.push(".lock");
    lock_name
}

#[cfg(test)]
mod tests {
    use std::fs;
    use std::io::Read;
    use std::os::unix::fs::PermissionsExt;
    use std::sync::{Arc, atomic::AtomicUsize, atomic::Ordering};

    use serde_json::json;
    use tempfile::TempDir;

    use super::*;

    fn writer_in(dir: &TempDir) -> JsonlEventWriter {
        JsonlEventWriter::new(dir.path().join("stream.jsonl"))
    }

    fn open_log(writer: &JsonlEventWriter) -> File {
        let parent = open_parent_dir(writer.path()).expect("verified parent");
        let name = writer.path().file_name().expect("file name");
        open_private_append(&parent, name, writer.path()).expect("open")
    }

    fn boundary_check(writer: &JsonlEventWriter, file: &File) -> Result<bool, EventLogError> {
        let parent = open_parent_dir(writer.path()).expect("verified parent");
        let name = writer.path().file_name().expect("file name");
        writer.needs_line_separator(file, &parent, name)
    }

    fn read_lines(path: &Path) -> Vec<String> {
        let mut text = String::new();
        File::open(path)
            .expect("log must exist")
            .read_to_string(&mut text)
            .expect("readable");
        text.lines().map(str::to_owned).collect()
    }

    fn mode_of(path: &Path) -> u32 {
        fs::metadata(path).expect("must exist").mode() & 0o7777
    }

    fn backup_names(dir: &TempDir) -> Vec<String> {
        let mut names: Vec<String> = fs::read_dir(dir.path())
            .expect("readable dir")
            .filter_map(Result::ok)
            .filter_map(|entry| entry.file_name().into_string().ok())
            .filter(|name| {
                name.strip_prefix("stream.jsonl.")
                    .is_some_and(is_backup_suffix)
            })
            .collect();
        names.sort_unstable();
        names
    }

    #[test]
    fn boundary_check_rejects_a_replaced_inode() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        fs::write(writer.path(), b"broken").expect("seed");
        let file = open_log(&writer);
        fs::rename(writer.path(), dir.path().join("old")).expect("rename");
        fs::write(writer.path(), b"replacement").expect("replace");
        assert!(boundary_check(&writer, &file).is_err());
        assert_eq!(fs::read(writer.path()).expect("read"), b"replacement");
    }

    #[test]
    fn boundary_check_rejects_a_symlink_to_a_different_inode() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        fs::write(writer.path(), b"broken").expect("seed");
        let file = open_log(&writer);
        let original = dir.path().join("old");
        fs::rename(writer.path(), &original).expect("rename");
        let other = dir.path().join("other");
        fs::write(&other, b"other").expect("other file");
        std::os::unix::fs::symlink(&other, writer.path()).expect("symlink");
        assert!(boundary_check(&writer, &file).is_err());
    }

    #[cfg(target_os = "linux")]
    #[test]
    fn boundary_check_rejects_a_replaced_fifo() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        fs::write(writer.path(), b"broken").expect("seed");
        let file = open_log(&writer);
        fs::remove_file(writer.path()).expect("remove");
        rustix::fs::mknodat(
            rustix::fs::CWD,
            writer.path(),
            rustix::fs::FileType::Fifo,
            Mode::RUSR | Mode::WUSR,
            0,
        )
        .expect("fifo");
        assert!(boundary_check(&writer, &file).is_err());
    }

    #[test]
    fn boundary_check_reports_revoked_read_permission() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        fs::write(writer.path(), b"broken").expect("seed");
        let file = open_log(&writer);
        fs::set_permissions(writer.path(), fs::Permissions::from_mode(0o200)).expect("revoke read");
        let result = boundary_check(&writer, &file);
        fs::set_permissions(writer.path(), fs::Permissions::from_mode(0o600))
            .expect("restore read");
        assert!(result.is_err());
        assert_eq!(fs::read(writer.path()).expect("read"), b"broken");
    }

    #[test]
    fn boundary_check_reports_a_missing_reader_path() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        fs::write(writer.path(), b"broken").expect("seed");
        let file = open_log(&writer);
        fs::remove_file(writer.path()).expect("remove");
        assert!(boundary_check(&writer, &file).is_err());
    }

    #[test]
    fn defaults_match_v1() {
        assert_eq!(DEFAULT_MAX_BYTES, 100 * 1024 * 1024);
        assert_eq!(DEFAULT_BACKUP_COUNT, 10);
        assert_eq!(DEFAULT_ERROR_PREFIX, "[security_events]");
    }

    #[test]
    fn probe_creates_an_empty_private_log() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);

        writer.probe().expect("probe");

        assert!(writer.path().exists());
        assert_eq!(fs::metadata(writer.path()).expect("metadata").len(), 0);
        assert_eq!(mode_of(writer.path()), 0o600);
    }

    #[test]
    fn appends_one_line_per_record() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        writer.write_or_raise(&json!({"a": 1})).expect("write");
        writer.write_or_raise(&json!({"b": 2})).expect("write");

        assert_eq!(read_lines(writer.path()), vec![r#"{"a":1}"#, r#"{"b":2}"#]);
    }

    /// v1 uses `ensure_ascii=False`, so non-ASCII stays literal.
    #[test]
    fn non_ascii_is_not_escaped() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        writer
            .write_or_raise(&json!({"msg": "中文 ok"}))
            .expect("write");
        assert_eq!(read_lines(writer.path()), vec![r#"{"msg":"中文 ok"}"#]);
    }

    #[test]
    fn creates_parent_directory_and_private_files() {
        let dir = TempDir::new().expect("temp dir");
        let path = dir.path().join("nested/deeper/stream.jsonl");
        let writer = JsonlEventWriter::new(&path);
        writer.write_or_raise(&json!({"a": 1})).expect("write");

        assert_eq!(mode_of(&path), 0o600);
        assert_eq!(mode_of(&writer.lock_path()), 0o600);
        assert_eq!(
            mode_of(path.parent().expect("has parent")) & 0o077,
            0,
            "parent directory must not be group/world accessible"
        );
    }

    #[test]
    fn tightens_a_previously_loose_log_file() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        fs::write(writer.path(), b"").expect("seed");
        fs::set_permissions(writer.path(), fs::Permissions::from_mode(0o644)).expect("chmod");

        writer.write_or_raise(&json!({"a": 1})).expect("write");
        assert_eq!(mode_of(writer.path()), 0o600);
    }

    /// v1 rotates when `size + line >= max_bytes`, i.e. on reaching the limit.
    #[test]
    fn rotation_triggers_on_reaching_the_limit_not_exceeding_it() {
        let dir = TempDir::new().expect("temp dir");
        let line = format!("{}\n", json!({"a": 1}));
        let line_len = u64::try_from(line.len()).expect("small");

        let writer = writer_in(&dir).with_max_bytes(line_len);
        writer.write_or_raise(&json!({"a": 1})).expect("write");

        // An empty log plus this line already reaches the limit, so v1 rotates
        // the (empty) file away first and leaves one backup behind.
        assert_eq!(backup_names(&dir).len(), 1);
        assert_eq!(read_lines(writer.path()), vec![r#"{"a":1}"#]);
    }

    #[test]
    fn no_rotation_below_the_limit() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir).with_max_bytes(1024);
        for _ in 0..5 {
            writer.write_or_raise(&json!({"a": 1})).expect("write");
        }
        assert!(backup_names(&dir).is_empty());
        assert_eq!(read_lines(writer.path()).len(), 5);
    }

    #[test]
    fn rotated_backups_keep_the_v1_name_shape_and_mode() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir).with_max_bytes(4);
        writer.write_or_raise(&json!({"a": 1})).expect("write");
        writer.write_or_raise(&json!({"a": 2})).expect("write");

        let names = backup_names(&dir);
        assert!(!names.is_empty(), "expected at least one backup");
        for name in &names {
            let suffix = name
                .strip_prefix("stream.jsonl.")
                .expect("prefix checked by filter");
            assert!(is_backup_suffix(suffix), "bad backup suffix {suffix}");
            assert_eq!(mode_of(&dir.path().join(name)), 0o600);
        }
    }

    #[test]
    fn same_millisecond_collisions_get_a_counter_suffix() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir).with_max_bytes(4).with_backup_count(50);
        // Many rotations in a tight loop force at least one same-millisecond
        // collision on any reasonably fast machine.
        for index in 0..40 {
            writer.write_or_raise(&json!({"a": index})).expect("write");
        }
        let names = backup_names(&dir);
        assert!(names.len() > 1);
        let counted = names
            .iter()
            .filter(|name| {
                name.strip_prefix("stream.jsonl.")
                    .is_some_and(|suffix| suffix.split('.').count() == 3)
            })
            .count();
        assert!(counted > 0, "expected a collision counter among {names:?}");
    }

    #[test]
    fn prunes_backups_beyond_the_retained_count() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir).with_max_bytes(4).with_backup_count(3);
        for index in 0..12 {
            writer.write_or_raise(&json!({"a": index})).expect("write");
        }
        assert_eq!(backup_names(&dir).len(), 3);
    }

    /// Pruning is by mtime, so an old-but-alphabetically-late backup goes first.
    #[test]
    fn pruning_orders_by_mtime_not_by_name() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir).with_max_bytes(4).with_backup_count(1);

        let stale = dir.path().join("stream.jsonl.99991231-235959.999");
        fs::write(&stale, b"old\n").expect("seed stale backup");
        let long_ago = std::time::SystemTime::UNIX_EPOCH + std::time::Duration::from_secs(1);
        filetime_set(&stale, long_ago);

        writer.write_or_raise(&json!({"a": 1})).expect("write");
        writer.write_or_raise(&json!({"a": 2})).expect("write");

        assert!(
            !stale.exists(),
            "the oldest backup by mtime must be pruned even though its name sorts last"
        );
    }

    /// Sets mtime without pulling in an extra dependency.
    fn filetime_set(path: &Path, when: std::time::SystemTime) {
        let file = File::options()
            .write(true)
            .open(path)
            .expect("openable for times update");
        let times = rustix::fs::Timestamps {
            last_access: to_timespec(when),
            last_modification: to_timespec(when),
        };
        rustix::fs::futimens(&file, &times).expect("futimens");
    }

    fn to_timespec(when: std::time::SystemTime) -> rustix::fs::Timespec {
        let delta = when
            .duration_since(std::time::SystemTime::UNIX_EPOCH)
            .expect("post-epoch");
        rustix::fs::Timespec {
            tv_sec: i64::try_from(delta.as_secs()).expect("fits"),
            tv_nsec: i64::from(delta.subsec_nanos()),
        }
    }

    #[test]
    fn tightens_pre_existing_backups_on_first_write() {
        let dir = TempDir::new().expect("temp dir");
        let legacy = dir.path().join("stream.jsonl.20240102-030405.678");
        fs::write(&legacy, b"legacy\n").expect("seed");
        fs::set_permissions(&legacy, fs::Permissions::from_mode(0o644)).expect("chmod");

        let unrelated = dir.path().join("stream.jsonl.notabackup");
        fs::write(&unrelated, b"x\n").expect("seed");
        fs::set_permissions(&unrelated, fs::Permissions::from_mode(0o644)).expect("chmod");

        let writer = writer_in(&dir);
        writer.write_or_raise(&json!({"a": 1})).expect("write");

        assert_eq!(mode_of(&legacy), 0o600);
        assert_eq!(
            mode_of(&unrelated),
            0o644,
            "files that do not match the rotation pattern must be left alone"
        );
    }

    /// A backup-shaped symlink must not carry the tighten through to its target.
    ///
    /// Anyone who can create a file next to the log could otherwise point a
    /// backup-shaped name at an arbitrary file and have the writer chmod it to
    /// `0600`. Both versions defend the same way: stat without following, then
    /// re-check through an `O_NOFOLLOW` descriptor.
    #[test]
    fn a_backup_shaped_symlink_is_left_alone_together_with_its_target() {
        let dir = TempDir::new().expect("temp dir");
        let target = dir.path().join("unrelated.txt");
        fs::write(&target, b"unrelated\n").expect("seed");
        fs::set_permissions(&target, fs::Permissions::from_mode(0o644)).expect("chmod");
        let link = dir.path().join("stream.jsonl.20260101-120000.100");
        std::os::unix::fs::symlink(&target, &link).expect("symlink");

        writer_in(&dir)
            .write_or_raise(&json!({"a": 1}))
            .expect("write");

        assert!(
            fs::symlink_metadata(&link)
                .expect("link metadata")
                .file_type()
                .is_symlink(),
            "the link itself must survive untouched"
        );
        assert_eq!(mode_of(&target), 0o644);
    }

    /// A symlinked stream path is refused instead of redirecting the append.
    ///
    /// The open used to follow the link, so a planted `stream.jsonl` symlink
    /// wrote the daemon's lines into an arbitrary target and tightened that
    /// target to `0600`. A legitimate stream file is never a symlink.
    #[test]
    fn a_symlinked_log_path_is_refused_without_touching_the_target() {
        let dir = TempDir::new().expect("temp dir");
        let target = dir.path().join("elsewhere.log");
        fs::write(&target, b"seed\n").expect("seed");
        fs::set_permissions(&target, fs::Permissions::from_mode(0o644)).expect("chmod");
        let writer = writer_in(&dir);
        std::os::unix::fs::symlink(&target, writer.path()).expect("symlink");

        let err = writer
            .write_or_raise(&json!({"k": "v"}))
            .expect_err("a symlinked stream path must be refused");
        assert!(err.to_string().contains("is a symlink"), "{err}");

        assert_eq!(fs::read(&target).expect("read target"), b"seed\n");
        assert_eq!(mode_of(&target), 0o644);
    }

    /// A dangling stream link must not create its target as a side effect.
    ///
    /// `O_CREAT` used to materialize the link target as this process's user.
    #[test]
    fn a_dangling_symlinked_log_path_is_refused_without_creating_the_target() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        let target = dir.path().join("nowhere.log");
        std::os::unix::fs::symlink(&target, writer.path()).expect("symlink");

        assert!(writer.write_or_raise(&json!({"k": "v"})).is_err());
        assert!(!target.exists(), "the link target must not be created");
        assert!(
            fs::symlink_metadata(writer.path())
                .expect("link metadata")
                .file_type()
                .is_symlink(),
            "the planted link must survive untouched"
        );
    }

    /// A symlinked lock path falls through to an unlocked write.
    ///
    /// v1 treats the lock as best effort, so the line still lands; the link
    /// target must not be followed or created through the lock open.
    #[test]
    fn a_symlinked_lock_path_falls_through_to_an_unlocked_write() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        let lock_target = dir.path().join("elsewhere.lock");
        std::os::unix::fs::symlink(&lock_target, writer.lock_path()).expect("lock symlink");

        writer.write_or_raise(&json!({"k": "v"})).expect("write");
        assert_eq!(read_lines(writer.path()), vec![r#"{"k":"v"}"#]);
        assert!(
            !lock_target.exists(),
            "the lock link target must not be created"
        );
    }

    /// A FIFO stream path fails closed instead of blocking the writer.
    ///
    /// `O_WRONLY|O_APPEND` on a reader-less FIFO blocks in `open(2)` forever,
    /// which would wedge the writer thread and its state mutex.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_fifo_log_path_fails_closed_instead_of_blocking_the_writer() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        rustix::fs::mknodat(
            rustix::fs::CWD,
            writer.path(),
            rustix::fs::FileType::Fifo,
            Mode::RUSR | Mode::WUSR,
            0,
        )
        .expect("fifo");

        let (sender, receiver) = std::sync::mpsc::channel();
        std::thread::spawn(move || {
            let _ = sender.send(writer.write_or_raise(&json!({"k": "v"})));
        });
        let outcome = receiver
            .recv_timeout(std::time::Duration::from_secs(5))
            .expect("a FIFO must not block the append");
        assert!(outcome.is_err(), "a FIFO stream path must be refused");
    }

    /// A symlinked parent directory is refused before anything is opened.
    ///
    /// `O_NOFOLLOW` on the final component does not protect ancestors: the
    /// pathname walk itself used to follow `alias`, append into `actual`, and
    /// tighten the target to `0600`.
    #[test]
    fn a_symlinked_parent_is_refused_without_touching_the_target() {
        let root = TempDir::new().expect("temp dir");
        let actual = root.path().join("actual");
        let logs = actual.join("logs");
        fs::create_dir_all(&logs).expect("actual logs");
        let target = logs.join("stream.jsonl");
        fs::write(&target, b"seed\n").expect("seed");
        fs::set_permissions(&target, fs::Permissions::from_mode(0o644)).expect("chmod");
        std::os::unix::fs::symlink(&actual, root.path().join("alias")).expect("parent symlink");

        let writer = JsonlEventWriter::new(root.path().join("alias/logs/stream.jsonl"));
        let err = writer
            .write_or_raise(&json!({"k": "v"}))
            .expect_err("a symlinked parent must be refused");
        assert!(err.to_string().contains("symlinked parent"), "{err}");

        assert_eq!(fs::read(&target).expect("read target"), b"seed\n");
        assert_eq!(mode_of(&target), 0o644);
        assert!(
            !logs.join("stream.jsonl.lock").exists(),
            "the lock must not be created through the refused parent"
        );
    }

    /// A dangling parent link must not have its target created.
    #[test]
    fn a_dangling_symlinked_parent_is_refused_without_creating_the_target() {
        let root = TempDir::new().expect("temp dir");
        let nowhere = root.path().join("nowhere");
        let alias = root.path().join("alias");
        std::os::unix::fs::symlink(&nowhere, &alias).expect("parent symlink");

        let writer = JsonlEventWriter::new(alias.join("stream.jsonl"));
        assert!(writer.write_or_raise(&json!({"k": "v"})).is_err());
        assert!(!nowhere.exists(), "the link target must not be created");
        assert!(
            fs::symlink_metadata(&alias)
                .expect("link metadata")
                .file_type()
                .is_symlink(),
            "the planted link must survive untouched"
        );
    }

    /// A more distant link is refused before any missing directory is created.
    #[test]
    fn a_distant_symlinked_ancestor_is_refused_without_creating_directories() {
        let root = TempDir::new().expect("temp dir");
        let real = root.path().join("real");
        fs::create_dir(&real).expect("real directory");
        std::os::unix::fs::symlink(&real, root.path().join("linked")).expect("ancestor symlink");

        let writer = JsonlEventWriter::new(root.path().join("linked/sub/stream.jsonl"));
        let err = writer
            .write_or_raise(&json!({"k": "v"}))
            .expect_err("a distant symlinked ancestor must be refused");
        assert!(err.to_string().contains("symlinked parent"), "{err}");
        assert!(!real.join("sub").exists());
        assert!(!real.join("sub/stream.jsonl").exists());
    }

    /// Replacing a parent after a successful write must not redirect later
    /// writes: the writer keeps using the directory handle it verified.
    #[test]
    fn replacing_a_parent_after_a_write_does_not_redirect_the_next_line() {
        let root = TempDir::new().expect("temp dir");
        let actual = root.path().join("actual");
        let elsewhere = root.path().join("elsewhere");
        fs::create_dir(&actual).expect("actual directory");
        fs::create_dir(&elsewhere).expect("elsewhere directory");
        let writer = JsonlEventWriter::new(actual.join("stream.jsonl"));
        writer
            .write_or_raise(&json!({"a": 1}))
            .expect("first write");

        let moved = root.path().join("moved");
        fs::rename(&actual, &moved).expect("move verified parent");
        std::os::unix::fs::symlink(&elsewhere, &actual).expect("replace parent with symlink");

        writer
            .write_or_raise(&json!({"a": 2}))
            .expect("second write");
        assert_eq!(
            read_lines(&moved.join("stream.jsonl")),
            vec![r#"{"a":1}"#, r#"{"a":2}"#]
        );
        assert!(!elsewhere.join("stream.jsonl").exists());
        assert!(!elsewhere.join("stream.jsonl.lock").exists());
    }

    #[test]
    fn rotation_handler_can_probe_the_same_writer_after_append() {
        let dir = TempDir::new().expect("temp dir");
        // The log and lock fit in NAME_MAX, but the timestamped backup does not.
        let path = dir.path().join("x".repeat(248));
        let (send, recv) = std::sync::mpsc::channel();
        let writer = Arc::new_cyclic(|weak: &std::sync::Weak<JsonlEventWriter>| {
            let weak = weak.clone();
            JsonlEventWriter::new(&path)
                .with_max_bytes(4)
                .with_error_handler(Box::new(move |_| {
                    let writer = weak.upgrade().expect("writer is still active");
                    // Avoid hanging the suite if the callback runs under either lock.
                    let unlocked = writer.state.try_lock().is_ok();
                    let lock = File::open(writer.lock_path()).expect("open lock");
                    let available = flock(&lock, FlockOperation::NonBlockingLockExclusive).is_ok();
                    drop(lock);
                    let probed = unlocked && available && writer.probe().is_ok();
                    let log = fs::read_to_string(writer.path()).expect("read log");
                    send.send((probed, log)).expect("report callback");
                }))
        });

        writer.write_or_raise(&1).expect("first write");
        assert!(recv.try_recv().is_err());
        writer
            .write_or_raise(&2)
            .expect("append despite failed rotation");
        let (probed, log) = recv.try_recv().expect("rotation callback");
        assert!(probed, "callback must be able to re-enter the writer");
        assert_eq!(log, "1\n2\n");
        assert!(recv.try_recv().is_err());
    }

    #[test]
    fn cleanup_defers_each_unlink_failure() {
        if rustix::process::geteuid().as_raw() == 0 {
            return;
        }
        let dir = TempDir::new().expect("temp dir");
        let (send, recv) = std::sync::mpsc::channel();
        let writer = writer_in(&dir)
            .with_backup_count(0)
            .with_error_handler(Box::new(move |_| send.send(()).expect("report error")));
        let paths = ["20260101-000000.001", "20260101-000000.002"]
            .map(|suffix| writer.path().with_extension(format!("jsonl.{suffix}")));
        for path in &paths {
            fs::write(path, b"{}\n").expect("create backup");
        }
        let parent = File::open(dir.path()).expect("open parent");
        let mut warnings = Vec::new();
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o500)).expect("deny unlink");
        writer.cleanup_old_backups(&parent, &mut warnings);
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700)).expect("restore");

        assert!(recv.try_recv().is_err(), "cleanup called a handler inline");
        assert_eq!(warnings.len(), paths.len());
        for expected in &paths {
            assert!(warnings.iter().any(|err| matches!(err,
                EventLogError::Io { operation: "remove backup", path, .. } if path == expected
            )));
        }
    }

    /// A rotation that cannot rename reports, and the write still lands.
    ///
    /// This is the one failure v1 forwards to `on_error` without failing the
    /// call: the log keeps growing past its limit, which is exactly the state an
    /// operator needs to hear about. A read-only parent directory reproduces it
    /// faithfully — `O_APPEND` on the existing file still works, only the rename
    /// is denied.
    #[test]
    fn a_rotation_that_cannot_rename_reports_and_still_appends() {
        let dir = TempDir::new().expect("temp dir");
        let path = dir.path().join("stream.jsonl");
        let errors = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&errors);
        let writer = JsonlEventWriter::new(&path)
            .with_max_bytes(1)
            .with_error_handler(Box::new(move |_| {
                counter.fetch_add(1, Ordering::SeqCst);
            }));

        writer.write(&json!({"a": 1}));
        assert_eq!(errors.load(Ordering::SeqCst), 0);

        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o500)).expect("chmod dir");
        writer.write(&json!({"a": 2}));
        fs::set_permissions(dir.path(), fs::Permissions::from_mode(0o700)).expect("restore");

        assert_eq!(errors.load(Ordering::SeqCst), 1);
        let contents = fs::read_to_string(&path).expect("read log");
        assert_eq!(
            contents.lines().count(),
            2,
            "a failed rotation must not cost the caller its line"
        );
    }

    #[test]
    fn write_swallows_failures_and_notifies() {
        let dir = TempDir::new().expect("temp dir");
        // A directory in place of the log file makes every open fail.
        let path = dir.path().join("stream.jsonl");
        fs::create_dir(&path).expect("seed directory");

        let calls = Arc::new(AtomicUsize::new(0));
        let counter = Arc::clone(&calls);
        let writer = JsonlEventWriter::new(&path).with_error_handler(Box::new(move |_| {
            counter.fetch_add(1, Ordering::SeqCst);
        }));

        writer.write(&json!({"a": 1}));
        assert_eq!(calls.load(Ordering::SeqCst), 1);

        let err = writer
            .write_or_raise(&json!({"a": 1}))
            .expect_err("write_or_raise must surface the failure");
        assert!(matches!(err, EventLogError::Io { .. }));
        assert_eq!(
            calls.load(Ordering::SeqCst),
            1,
            "write_or_raise must not invoke the swallow-path handler"
        );
    }

    /// A record whose serialization always fails, standing in for v1's
    /// `json.dumps` `TypeError` on unserializable payloads.
    struct Unserializable;

    impl Serialize for Unserializable {
        fn serialize<S: serde::Serializer>(&self, _serializer: S) -> Result<S::Ok, S::Error> {
            Err(serde::ser::Error::custom("record is not serializable"))
        }
    }

    #[test]
    fn write_swallows_panicking_error_handlers() {
        let dir = TempDir::new().expect("temp dir");
        let path = dir.path().join("stream.jsonl");
        fs::create_dir(&path).expect("seed directory");
        let writer = JsonlEventWriter::new(&path).with_error_handler(Box::new(|_| {
            panic!("error handler failure");
        }));

        assert!(
            std::panic::catch_unwind(AssertUnwindSafe(|| writer.write(&json!({"a": 1})))).is_ok()
        );
    }

    #[test]
    fn write_swallows_serialization_failures() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        let err = writer
            .write_or_raise(&Unserializable)
            .expect_err("unserializable records must fail");
        assert!(matches!(err, EventLogError::Serialize(_)));

        writer.write(&Unserializable);
        assert!(
            !writer.path().exists(),
            "a serialization failure must not create the log file"
        );
    }

    #[test]
    fn concurrent_writers_do_not_lose_lines() {
        let dir = TempDir::new().expect("temp dir");
        let path = dir.path().join("stream.jsonl");
        let writer = Arc::new(JsonlEventWriter::new(&path));

        std::thread::scope(|scope| {
            for thread_id in 0..4 {
                let writer = Arc::clone(&writer);
                scope.spawn(move || {
                    for index in 0..25 {
                        writer
                            .write_or_raise(&json!({"t": thread_id, "i": index}))
                            .expect("write");
                    }
                });
            }
        });

        assert_eq!(read_lines(&path).len(), 100);
    }

    #[test]
    fn backup_suffix_matcher_mirrors_the_v1_regex() {
        for good in [
            "20240102-030405.678",
            "20240102-030405.678.1",
            "20240102-030405.678.999",
        ] {
            assert!(is_backup_suffix(good), "{good} should match");
        }
        for bad in [
            "",
            "notabackup",
            "2024010-030405.678",
            "20240102-03045.678",
            "20240102-030405.67",
            "20240102-030405.6789",
            "20240102-030405.678.",
            "20240102-030405.678.1.2",
            "20240102-030405.678.x",
            "20240102030405.678",
            "lock",
        ] {
            assert!(!is_backup_suffix(bad), "{bad} should not match");
        }
    }

    #[test]
    fn lock_path_is_the_log_name_plus_lock() {
        let writer = JsonlEventWriter::new("/tmp/a/stream.jsonl");
        assert_eq!(writer.lock_path(), Path::new("/tmp/a/stream.jsonl.lock"));
    }

    #[test]
    fn accessors_report_configuration() {
        let writer = JsonlEventWriter::new("/tmp/a/stream.jsonl")
            .with_max_bytes(7)
            .with_backup_count(2)
            .with_error_prefix("[x]");
        assert_eq!(writer.max_bytes(), 7);
        assert_eq!(writer.backup_count(), 2);
        assert_eq!(writer.error_prefix(), "[x]");
        assert!(format!("{writer:?}").contains("has_error_handler: false"));
    }

    /// Traversal needs search permission on an ancestor, not read permission.
    ///
    /// Opening every ancestor `O_RDONLY` fails with `EACCES` under a
    /// search-only directory even though a known child path is writable. Root
    /// bypasses the permission check, so this regression only runs non-root.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_search_only_ancestor_still_appends() {
        if rustix::process::geteuid().as_raw() == 0 {
            return;
        }
        let dir = TempDir::new().expect("temp dir");
        let ancestor = dir.path().join("ancestor");
        let logs = ancestor.join("logs");
        fs::create_dir_all(&logs).expect("directories");
        fs::set_permissions(&logs, fs::Permissions::from_mode(0o700)).expect("logs mode");
        fs::set_permissions(&ancestor, fs::Permissions::from_mode(0o300))
            .expect("search-only ancestor");

        let path = logs.join("stream.jsonl");
        let result = JsonlEventWriter::new(&path).write_or_raise(&json!({"new": 1}));
        fs::set_permissions(&ancestor, fs::Permissions::from_mode(0o700)).expect("restore");

        result.expect("append through a search-only ancestor");
        assert_eq!(read_lines(&path), ["{\"new\":1}"]);
        assert_eq!(mode_of(&path), 0o600);
    }

    /// Retention counts backups by metadata, not by whether they can be read.
    ///
    /// Skipping an unreadable regular backup silently exceeds `backup_count`;
    /// the writer can still unlink it through the verified directory.
    #[cfg(target_os = "linux")]
    #[test]
    fn unreadable_regular_backups_still_count_toward_retention() {
        let dir = TempDir::new().expect("temp dir");
        let writer = writer_in(&dir);
        let backup = dir.path().join("stream.jsonl.20240102-030405.678");
        fs::write(&backup, b"old\n").expect("seed backup");
        fs::set_permissions(&backup, fs::Permissions::from_mode(0o000)).expect("unreadable backup");

        let result = writer
            .with_max_bytes(1)
            .with_backup_count(0)
            .write_or_raise(&json!({"new": 1}));

        result.expect("append with rotation");
        assert!(
            !backup.exists(),
            "an unreadable backup must still be pruned"
        );
        assert!(backup_names(&dir).is_empty(), "retention keeps no backups");
    }
}
