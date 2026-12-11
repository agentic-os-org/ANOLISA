//! Mount-wide lock for tools that rewrite an existing memory file.
//!
//! `mem_edit` reads a file, replaces one match and publishes the result with
//! `write_atomic` (temp file + rename). Requests can be handled concurrently,
//! and several agent-memory processes may share one store, so without a lock
//! two edits of one file both read the old body, both report success, and the
//! later rename silently discards the other edit. A `mem_append` or an
//! overwriting `mem_write` that lands between an edit's read and its rename
//! is lost the same way.
//!
//! `memory_task_save` (update by id) and `memory_task_close` read the stored
//! task, merge fields and write it back, so two unserialized updates of one
//! task lose fields the same way.
//!
//! `mem_edit`, `memory_task_save` and `memory_task_close` hold this lock from
//! the read to the write; `mem_append` and `mem_write` hold it for their write
//! step. Other writers (user profile, import, remove, ...) do not take it.
//! The lock serializes writers only; readers can still observe a task file
//! while it is being rewritten in place (see #9564).

use std::fs::File;
use std::os::fd::AsFd;
use std::path::Path;

use nix::fcntl::{Flock, FlockArg, OFlag};
use nix::sys::stat::Mode;

use crate::error::{MemoryError, Result};
use crate::service::MemoryService;

/// Block until this process holds the exclusive write lock of the mount.
///
/// Each call opens its own file description, so threads of one process
/// contend as well as separate processes. The lock file is never unlinked:
/// replacing it would let two holders lock different inodes.
pub(crate) fn lock(svc: &MemoryService) -> Result<Flock<File>> {
    let rel = Path::new(svc.mount.meta_dir_name()).join(".write.lock");
    let file = crate::safe_fs::open_in_root(
        svc.mount.root_fd.as_fd(),
        &rel,
        OFlag::O_RDWR | OFlag::O_CREAT | OFlag::O_NONBLOCK,
        Mode::from_bits_truncate(0o600),
    )?;
    if !file.metadata()?.is_file() {
        return Err(MemoryError::InvalidArgument(format!(
            "file write lock is not a regular file: {}",
            svc.mount.root.join(&rel).display()
        )));
    }
    Flock::lock(file, FlockArg::LockExclusive)
        .map_err(|(_, e)| MemoryError::Other(format!("lock file write: {e}")))
}
