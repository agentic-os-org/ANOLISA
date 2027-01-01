//! Store the task scope the user establishes for each native session.

use std::fs::{self, DirBuilder, File};
use std::io::{self, Read as _, Write as _};
use std::os::unix::fs::{DirBuilderExt as _, MetadataExt as _};
use std::path::{Path, PathBuf};

use asc_intent::drift::Task;
use chrono::Utc;
use clap::ValueEnum;
use rustix::fs::{FlockOperation, OFlags, flock, open};
use serde::{Deserialize, Serialize};
use sha2::{Digest as _, Sha256};
use uuid::Uuid;

use super::IntentFailure;

const SNAPSHOT_BYTES: usize = 4096;
const UPDATE_TTL_SECONDS: i64 = 120;
const STORAGE: IntentFailure = IntentFailure::Session("cannot access private task state");

#[derive(Clone, Copy, Debug, ValueEnum)]
pub(super) enum Runtime {
    Cosh,
    Qoder,
}

impl Runtime {
    pub(super) const fn name(self) -> &'static str {
        match self {
            Self::Cosh => "cosh",
            Self::Qoder => "qoder",
        }
    }
}

pub(super) fn valid_session_id(value: &str) -> bool {
    !value.is_empty()
        && value.len() <= 128
        && value
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'-' | b'_' | b'.' | b':'))
}

pub(super) struct Snapshot {
    pub(super) task: Option<Task>,
    pub(super) revision: String,
}

#[derive(Deserialize, Serialize)]
#[serde(deny_unknown_fields)]
struct StoredTask {
    // Make each confirmed activation unique even when an old goal is restored.
    instance: String,
    task: Task,
}

#[derive(Deserialize, Serialize)]
struct PendingUpdate {
    code: String,
    previous_revision: Option<String>,
    task: Task,
    expires_at: i64,
}

struct SessionWrite {
    path: PathBuf,
    _lock: rustix::fd::OwnedFd,
}

impl Snapshot {
    /// Write only while the active revision still matches the caller's snapshot.
    pub(super) fn save(
        host: Runtime,
        session: &str,
        task: &Task,
        expected_revision: Option<&str>,
    ) -> Result<(), IntentFailure> {
        let write = SessionWrite::lock(host, session)?;
        let current = Self::read_path(&write.path)?;
        if current.as_ref().map(|stored| stored.revision.as_str()) != expected_revision {
            return Err(IntentFailure::Session(
                "the task changed before this update was applied",
            ));
        }
        write_task(&write.path, task)
    }

    /// Stores a proposal independently of the active task so tool calls keep using it.
    pub(super) fn stage_update(
        host: Runtime,
        session: &str,
        task: Task,
    ) -> Result<(String, Option<Task>), IntentFailure> {
        let write = SessionWrite::lock(host, session)?;
        let current = Self::read_path(&write.path)?;
        let pending = PendingUpdate {
            code: Uuid::new_v4().to_string(),
            previous_revision: current.as_ref().map(|snapshot| snapshot.revision.clone()),
            task,
            expires_at: Utc::now().timestamp() + UPDATE_TTL_SECONDS,
        };
        write_private(&write.path.with_extension("pending"), &pending)?;
        Ok((pending.code, current.and_then(|snapshot| snapshot.task)))
    }

    pub(super) fn confirm_update(
        host: Runtime,
        session: &str,
        code: &str,
    ) -> Result<bool, IntentFailure> {
        let write = SessionWrite::lock(host, session)?;
        let pending_path = write.path.with_extension("pending");
        let Some(raw) = read_private(&pending_path)? else {
            return Ok(false);
        };
        let pending: PendingUpdate = serde_json::from_str(&raw).map_err(|_| STORAGE)?;
        if pending.expires_at <= Utc::now().timestamp() {
            remove_pending(&pending_path)?;
            return Ok(false);
        }
        if code != pending.code {
            return Ok(false);
        }
        let current = Self::read_path(&write.path)?;
        // Consume the code under the same lock as the active-task write. If a write
        // fails, the old task remains active and the user must request a fresh update.
        remove_pending(&pending_path)?;
        if current.map(|snapshot| snapshot.revision) != pending.previous_revision {
            return Ok(false);
        }
        write_task(&write.path, &pending.task)?;
        Ok(true)
    }

    pub(super) fn cancel_update(host: Runtime, session: &str) -> Result<(), IntentFailure> {
        let write = SessionWrite::lock(host, session)?;
        remove_pending(&write.path.with_extension("pending"))
    }

    pub(super) fn read(host: Runtime, session: &str) -> Result<Option<Self>, IntentFailure> {
        let Some(directory) = directory(false)? else {
            return Ok(None);
        };
        Self::read_path(&path(&directory, host, session))
    }

    fn read_path(path: &Path) -> Result<Option<Self>, IntentFailure> {
        let Some(raw) = read_private(path)? else {
            return Ok(None);
        };
        let task = match serde_json::from_str::<StoredTask>(&raw) {
            Ok(stored) => Some(stored.task),
            Err(_) => serde_json::from_str::<Option<Task>>(&raw).map_err(|_| STORAGE)?,
        };
        let revision = format!("{:x}", Sha256::digest(raw.as_bytes()));
        Ok(Some(Self { task, revision }))
    }
}

impl SessionWrite {
    fn lock(host: Runtime, session: &str) -> Result<Self, IntentFailure> {
        let directory = directory(true)?.ok_or(STORAGE)?;
        let path = path(&directory, host, session);
        let lock = open(
            path.with_extension("lock"),
            OFlags::CREATE | OFlags::WRONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC,
            rustix::fs::Mode::RUSR | rustix::fs::Mode::WUSR,
        )
        .map_err(|_| STORAGE)?;
        flock(&lock, FlockOperation::NonBlockingLockExclusive).map_err(|_| STORAGE)?;
        Ok(Self { path, _lock: lock })
    }
}

fn read_private(path: &Path) -> Result<Option<String>, IntentFailure> {
    let file = match open(
        path,
        OFlags::RDONLY | OFlags::NOFOLLOW | OFlags::CLOEXEC | OFlags::NONBLOCK,
        rustix::fs::Mode::empty(),
    ) {
        Ok(fd) => File::from(fd),
        Err(rustix::io::Errno::NOENT) => return Ok(None),
        Err(_) => return Err(STORAGE),
    };
    let metadata = file.metadata().map_err(|_| STORAGE)?;
    if !metadata.is_file() || !owned_private(&metadata) {
        return Err(STORAGE);
    }
    let mut raw = String::new();
    file.take(SNAPSHOT_BYTES as u64 + 1)
        .read_to_string(&mut raw)
        .map_err(|_| STORAGE)?;
    if raw.len() > SNAPSHOT_BYTES {
        return Err(STORAGE);
    }
    Ok(Some(raw))
}

fn write_task(path: &Path, task: &Task) -> Result<(), IntentFailure> {
    write_private(
        path,
        &StoredTask {
            instance: Uuid::new_v4().to_string(),
            task: task.clone(),
        },
    )
}

fn write_private(path: &Path, value: &impl Serialize) -> Result<(), IntentFailure> {
    let raw = serde_json::to_vec(value).map_err(|_| STORAGE)?;
    if raw.len() > SNAPSHOT_BYTES {
        return Err(STORAGE);
    }
    let mut pending =
        tempfile::NamedTempFile::new_in(path.parent().ok_or(STORAGE)?).map_err(|_| STORAGE)?;
    pending.as_file_mut().write_all(&raw).map_err(|_| STORAGE)?;
    pending.persist(path).map_err(|_| STORAGE)?;
    Ok(())
}

fn remove_pending(path: &Path) -> Result<(), IntentFailure> {
    match fs::remove_file(path) {
        Ok(()) => Ok(()),
        Err(error) if error.kind() == io::ErrorKind::NotFound => Ok(()),
        Err(_) => Err(STORAGE),
    }
}

fn path(directory: &Path, host: Runtime, session: &str) -> PathBuf {
    let key = Sha256::digest(session.as_bytes());
    directory.join(format!("{}-{key:x}.json", host.name()))
}

fn owned_private(metadata: &fs::Metadata) -> bool {
    // The six low mode bits hold group and other permissions.
    metadata.uid() == nix::unistd::geteuid().as_raw() && metadata.mode().trailing_zeros() >= 6
}

fn directory(create: bool) -> Result<Option<PathBuf>, IntentFailure> {
    let state = dirs::state_dir().ok_or(STORAGE)?;
    let directory = state.join("agent-sec-core/intent-drift");
    if create {
        DirBuilder::new()
            .mode(0o700)
            .recursive(true)
            .create(&directory)
            .map_err(|_| STORAGE)?;
    }
    match fs::symlink_metadata(&directory) {
        Ok(metadata) if metadata.is_dir() && owned_private(&metadata) => Ok(Some(directory)),
        Err(error) if !create && error.kind() == io::ErrorKind::NotFound => Ok(None),
        _ => Err(STORAGE),
    }
}
