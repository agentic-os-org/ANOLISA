//! Fallback staging keeps a private name until publication so recovery can reclaim it.

use super::claim::{record_conflict, retire_conflict};
use super::{cstring, directory, from_metadata, link_descriptor, opened, parent, Identity};
use crate::store::{Error, Result};
use sha2::{Digest, Sha256};
use std::{
    ffi::{CString, OsStr},
    fs::File,
    io::{Read, Seek, SeekFrom, Write},
    os::fd::{AsRawFd, FromRawFd},
    path::{Path, PathBuf},
    sync::atomic::{AtomicU64, Ordering},
};

/// Prefix of fallback staging files; recovery only reclaims names carrying the
/// owning transaction id after it.
pub(super) const STAGING_PREFIX: &str = ".aw-staging-";

/// The fallback staging name `owner` generates for one attempt. This is the only
/// place the shape is formatted, so the parser below cannot drift from the writer.
fn staged_name(owner: &str, pid: u32, sequence: u64) -> String {
    format!("{STAGING_PREFIX}{owner}-{pid}-{sequence}")
}

/// True when `name` is exactly the fallback staging name `owner` generates:
/// `.aw-staging-<owner>-<pid>-<sequence>`. A same-prefix name with any other
/// suffix is not ours to reclaim, so recovery never deletes it.
pub(in crate::store::transaction) fn staging_name(name: &OsStr, owner: &str) -> bool {
    let Some(name) = name.to_str() else {
        return false;
    };
    let Some(rest) = name.strip_prefix(STAGING_PREFIX) else {
        return false;
    };
    let Some(rest) = rest.strip_prefix(owner) else {
        return false;
    };
    let Some(rest) = rest.strip_prefix('-') else {
        return false;
    };
    let mut parts = rest.split('-');
    let (Some(pid), Some(sequence), None) = (parts.next(), parts.next(), parts.next()) else {
        return false;
    };
    let (Ok(pid_value), Ok(sequence_value)) = (pid.parse::<u32>(), sequence.parse::<u64>()) else {
        return false;
    };
    // Require the canonical spelling `staged_name` emits: a leading zero or an
    // out-of-range value can never come from the writer, so such a name is not
    // ours to reclaim.
    staged_name(owner, pid_value, sequence_value) == name
}

#[derive(Debug)]
pub(in crate::store::transaction) struct Staged {
    pub(in crate::store::transaction) identity: Identity,
    file: File,
    fallback: Option<NamedStaging>,
}

/// Anonymous staging file that still has a name: a crash leaves evidence
/// recovery can reclaim, and every error removes the name before it returns.
#[derive(Debug)]
struct NamedStaging {
    directory: File,
    name: Option<CString>,
    /// Identity of the inode the name was created for: a name resolving to a
    /// different inode belongs to whoever replaced it, not to this staging file.
    identity: (u64, u64),
}

impl NamedStaging {
    fn disarm(&mut self) {
        self.name = None;
    }
}

impl Drop for NamedStaging {
    fn drop(&mut self) {
        let Some(name) = self.name.clone() else {
            return;
        };
        // A name that changed hands is moved aside, found to be somebody else's
        // and put back, so no error path deletes an unrelated entry.
        let _ = reclaim(&self.directory, Path::new("."), &name, self.identity);
    }
}

/// True when `name`, resolved through the anchored directory, still refers to
/// the regular file identified by `(dev, ino)`.
fn names_identity(directory: &File, name: &CString, identity: (u64, u64)) -> bool {
    // SAFETY: name is one child of a live directory and status is writable.
    let mut status: libc::stat = unsafe { std::mem::zeroed() };
    let listed = unsafe {
        libc::fstatat(
            directory.as_raw_fd(),
            name.as_ptr(),
            &mut status,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    };
    listed == 0
        && status.st_mode & libc::S_IFMT == libc::S_IFREG
        && (status.st_dev as u64, status.st_ino as u64) == identity
}

/// Prefix of the transient name a reclaim moves an entry to. The identity the
/// entry was expected to have and its original name follow, so a later pass can
/// tell an interrupted reclaim of our own file from a replacement that took the
/// name even when no record could be written.
const SCRATCH_PREFIX: &str = ".aw-conflict-reclaim-";

/// Move-aside name that carries the expected identity and the original name.
fn scratch_name(name: &CString, expected: (u64, u64)) -> Result<CString> {
    cstring(OsStr::new(&format!(
        "{SCRATCH_PREFIX}{}-{}-{}",
        expected.0,
        expected.1,
        name.to_string_lossy()
    )))
}

/// One interrupted move-aside: the name as it is now, the name it came from and
/// the identity the moved entry was expected to have.
struct Scratch {
    name: CString,
    original: CString,
    expected: (u64, u64),
    record: bool,
}

/// True when `name` is the conflict record this transaction writes for one of its
/// staging entries; retiring such a record moves that name aside as well.
fn record_name(name: &OsStr, owner: &str) -> bool {
    let Some(rest) = name
        .to_str()
        .and_then(|name| name.strip_prefix(super::claim::CONFLICT_PREFIX))
    else {
        return false;
    };
    staging_name(OsStr::new(rest), owner)
}

/// Parse a move-aside name, but only when the original name is one `owner`
/// generates: anything else stays where it is for the conflict report.
fn parse_scratch(name: &OsStr, owner: &str) -> Option<Scratch> {
    let rest = name.to_str()?.strip_prefix(SCRATCH_PREFIX)?;
    let (device, rest) = rest.split_once('-')?;
    let (inode, original) = rest.split_once('-')?;
    let (device, inode): (u64, u64) = (device.parse().ok()?, inode.parse().ok()?);
    let original = OsStr::new(original);
    let staged = staging_name(original, owner);
    let record = !staged && record_name(original, owner);
    if !staged && !record {
        return None;
    }
    Some(Scratch {
        name: cstring(name).ok()?,
        original: cstring(original).ok()?,
        expected: (device, inode),
        record,
    })
}

/// Move `from` to `to` without replacing anything; `Ok(false)` when `from` is gone.
pub(in crate::store::transaction) fn rename_noreplace(
    directory: &File,
    from: &CString,
    to: &CString,
    path: &Path,
) -> Result<bool> {
    // SAFETY: both names are one-component children of the same live directory.
    let renamed = unsafe {
        libc::renameat2(
            directory.as_raw_fd(),
            from.as_ptr(),
            directory.as_raw_fd(),
            to.as_ptr(),
            libc::RENAME_NOREPLACE,
        )
    };
    if renamed == 0 {
        return Ok(true);
    }
    let error = std::io::Error::last_os_error();
    match error.raw_os_error() {
        Some(libc::ENOENT) => Ok(false),
        _ => Err(Error::Filesystem {
            operation: "move a staging entry aside",
            path: path.to_owned(),
            source: error,
        }),
    }
}

/// Identity of the regular file `name` currently resolves to through
/// `directory`; `None` when it is gone, unreadable or not a regular file.
pub(in crate::store::transaction) fn identity_at(
    directory: &File,
    name: &CString,
) -> Result<Option<(u64, u64)>> {
    let mut status: libc::stat = unsafe { std::mem::zeroed() };
    // SAFETY: name is one child of a live directory and status is writable.
    if unsafe {
        libc::fstatat(
            directory.as_raw_fd(),
            name.as_ptr(),
            &mut status,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } != 0
    {
        let error = std::io::Error::last_os_error();
        return match error.raw_os_error() {
            Some(libc::ENOENT | libc::EACCES | libc::EPERM) => Ok(None),
            _ => Err(error.into()),
        };
    }
    if status.st_mode & libc::S_IFMT != libc::S_IFREG {
        return Ok(None);
    }
    Ok(Some((status.st_dev as u64, status.st_ino as u64)))
}

/// Undo a move-aside that a crash interrupted. The encoded identity decides:
/// a move-aside that still holds our file is put back, and one that holds a
/// replacement is recorded first and then put back, so every later pass keeps
/// the entry instead of reclaiming it.
pub(super) fn restore_scratch(directory: &File, path: &Path, owner: &str) -> Result<()> {
    for entry in super::entries_in(directory, path)? {
        let Some(name) = entry.file_name() else {
            continue;
        };
        let Some(scratch) = parse_scratch(name, owner) else {
            continue;
        };
        let Some(actual) = identity_at(directory, &scratch.name)? else {
            // Not a regular file any more: leave it for the conflict report.
            continue;
        };
        if actual != scratch.expected {
            // The name changed hands before the move-aside. Record it before the
            // entry gets its name back; a record that cannot be written (the name
            // is already occupied) leaves the name here, where the encoded
            // identity keeps it foreign. A moved-aside record is simply put back:
            // the record is only honoured when its own identity matches.
            if !scratch.record {
                let _recorded = record_conflict(directory, path, &scratch.original)?;
            }
        } else if !scratch.record {
            // The move-aside still holds our file. A record left behind by an
            // earlier occupant must not keep it a conflict after that occupant
            // went away, so it is retired before the name comes back.
            retire_conflict(directory, path, &scratch.original)?;
        }
        match rename_noreplace(directory, &scratch.name, &scratch.original, path) {
            Ok(_) => {}
            // The original name is taken again. Record the occupying entry before
            // leaving the move-aside in place: a later scan would otherwise take
            // the occupant's current inode as the entry it is allowed to remove.
            // A record that cannot be written aborts the pass before any removal.
            Err(Error::Filesystem { source, .. })
                if source.raw_os_error() == Some(libc::EEXIST) && !scratch.record =>
            {
                let _recorded = record_conflict(directory, path, &scratch.original)?;
            }
            Err(error) => return Err(error),
        }
    }
    Ok(())
}

/// Remove `name` only while it still refers to `expected`, without recording
/// anything. A name that changed hands is put back and reported as `false`.
pub(in crate::store::transaction) fn remove_verified(
    directory: &File,
    path: &Path,
    name: &CString,
    expected: (u64, u64),
) -> Result<bool> {
    let scratch = scratch_name(name, expected)?;
    if !rename_noreplace(directory, name, &scratch, path)? {
        return Ok(true);
    }
    if !names_identity(directory, &scratch, expected) {
        let _ = rename_noreplace(directory, &scratch, name, path);
        return Ok(false);
    }
    // SAFETY: scratch is one child of the live directory.
    if unsafe { libc::unlinkat(directory.as_raw_fd(), scratch.as_ptr(), 0) } != 0 {
        let error = std::io::Error::last_os_error();
        if error.raw_os_error() != Some(libc::ENOENT) {
            return Err(Error::Filesystem {
                operation: "remove the verified staging file",
                path: path.to_owned(),
                source: error,
            });
        }
    }
    Ok(true)
}

/// Remove `name` only while it still refers to `expected`. The name is moved
/// aside first, so the entry that is checked is exactly the entry that gets
/// removed: a replacement arriving after the check is put back under its own
/// name and reported instead of being deleted.
pub(super) fn reclaim(
    directory: &File,
    path: &Path,
    name: &CString,
    expected: (u64, u64),
) -> Result<bool> {
    let scratch = scratch_name(name, expected)?;
    if !rename_noreplace(directory, name, &scratch, path)? {
        return Ok(true);
    }
    if names_identity(directory, &scratch, expected) {
        // SAFETY: scratch is one child of the live directory.
        if unsafe { libc::unlinkat(directory.as_raw_fd(), scratch.as_ptr(), 0) } != 0 {
            let error = std::io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ENOENT) {
                return Err(Error::Filesystem {
                    operation: "remove the verified staging file",
                    path: path.to_owned(),
                    source: error,
                });
            }
        }
        return Ok(true);
    }
    // The name changed hands: record it before the entry goes back under its own
    // name, so a later pass still knows the entry is not ours even though this
    // pass only reports it in memory. A record that cannot be written leaves the
    // entry under the move-aside name, which the encoded identity keeps foreign.
    let _recorded = record_conflict(directory, path, name)?;
    if !rename_noreplace(directory, &scratch, name, path)? {
        return Err(Error::Filesystem {
            operation: "put a replaced staging entry back",
            path: path.to_owned(),
            source: std::io::Error::from_raw_os_error(libc::EEXIST),
        });
    }
    Ok(false)
}

/// Outcome of reclaiming the staging entries of one transaction.
#[derive(Debug)]
pub(in crate::store::transaction) struct Cleanup {
    pub(in crate::store::transaction) removed: Vec<PathBuf>,
    pub(in crate::store::transaction) conflicts: Vec<PathBuf>,
}

pub(in crate::store::transaction) fn anonymous(
    parent: &Path,
    owner: &str,
    mode: u32,
    write: impl FnOnce(&mut File) -> Result<()>,
) -> Result<Staged> {
    let directory = directory(parent)?;
    let (mut file, fallback) = anonymous_file(&directory, parent, owner, mode)?;
    write(&mut file)?;
    #[cfg(test)]
    check_staging_write(parent)?;
    #[cfg(test)]
    check_staging_sync(parent)?;
    // SAFETY: the file descriptor is live; mode contains only ordinary permission bits.
    if unsafe { libc::fchmod(file.as_raw_fd(), mode) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    file.sync_all()?;
    let metadata = file.metadata()?;
    use std::io::{Seek, SeekFrom};
    file.seek(SeekFrom::Start(0))?;
    let mut hash = Sha256::new();
    std::io::copy(&mut file, &mut hash)?;
    Ok(Staged {
        identity: from_metadata(&metadata, format!("{:x}", hash.finalize())),
        file,
        fallback,
    })
}

// overlayfs and a few other filesystems reject O_TMPFILE; the caller falls
// back to a named staging file that publish moves into place with a rename.
fn unsupported_tmpfile(error: &std::io::Error) -> bool {
    matches!(
        error.raw_os_error(),
        Some(libc::EOPNOTSUPP | libc::EINVAL | libc::ENOSYS | libc::EISDIR)
    )
}

fn anonymous_file(
    directory: &File,
    parent: &Path,
    owner: &str,
    mode: u32,
) -> Result<(File, Option<NamedStaging>)> {
    let attempt = opened(
        directory,
        OsStr::new("."),
        libc::O_TMPFILE | libc::O_RDWR,
        mode,
    );
    // When armed, the fault stands in for a filesystem that rejects O_TMPFILE,
    // so the fallback runs even on filesystems that support it.
    #[cfg(test)]
    let attempt = super::faults::check_tmpfile().and(attempt);
    match attempt {
        Ok(file) => Ok((file, None)),
        Err(Error::Io(source)) if unsupported_tmpfile(&source) => {
            let (file, staging) = named_anonymous(directory, parent, owner)?;
            Ok((file, Some(staging)))
        }
        Err(Error::Io(source)) => Err(Error::Filesystem {
            operation: "openat(O_TMPFILE) for anonymous package staging",
            path: parent.to_owned(),
            source,
        }),
        Err(error) => Err(error),
    }
}

static ANONYMOUS_SEQUENCE: AtomicU64 = AtomicU64::new(0);

/// Claim a fresh private name and install its cleanup guard before anything
/// else can fail on the opened descriptor.
fn named_anonymous(directory: &File, parent: &Path, owner: &str) -> Result<(File, NamedStaging)> {
    // Clone the anchor first: a clone failure must leave no named file behind.
    let held = directory.try_clone()?;
    for _ in 0..64 {
        let sequence = ANONYMOUS_SEQUENCE.fetch_add(1, Ordering::Relaxed);
        let name = cstring(OsStr::new(&staged_name(
            owner,
            std::process::id(),
            sequence,
        )))?;
        // SAFETY: held is a live directory and name is one fresh child;
        // O_EXCL claims it without following symlinks.
        let fd = unsafe {
            libc::openat(
                held.as_raw_fd(),
                name.as_ptr(),
                libc::O_CREAT
                    | libc::O_EXCL
                    | libc::O_RDWR
                    | libc::O_CLOEXEC
                    | libc::O_NOFOLLOW
                    | libc::O_NONBLOCK,
                0o600,
            )
        };
        if fd < 0 {
            let error = std::io::Error::last_os_error();
            if error.raw_os_error() == Some(libc::EEXIST) {
                continue;
            }
            return Err(Error::Filesystem {
                operation: "create named staging file (O_TMPFILE fallback)",
                path: parent.to_owned(),
                source: error,
            });
        }
        // SAFETY: successful openat transferred ownership of a new descriptor.
        let file = unsafe { File::from_raw_fd(fd) };
        let mut status: libc::stat = unsafe { std::mem::zeroed() };
        // SAFETY: the descriptor is live and status is writable.
        if unsafe { libc::fstat(file.as_raw_fd(), &mut status) } != 0 {
            let error = std::io::Error::last_os_error();
            // The name was created here, so it is still ours to remove.
            // SAFETY: name is one child of the live anchored directory.
            unsafe { libc::unlinkat(held.as_raw_fd(), name.as_ptr(), 0) };
            return Err(error.into());
        }
        // The guard exists before the descriptor can be used by fallible code.
        return Ok((
            file,
            NamedStaging {
                directory: held,
                name: Some(name),
                identity: (status.st_dev as u64, status.st_ino as u64),
            },
        ));
    }
    Err(Error::Filesystem {
        operation: "create named staging file (O_TMPFILE fallback)",
        path: parent.to_owned(),
        source: std::io::Error::from_raw_os_error(libc::EEXIST),
    })
}

/// Require the held file to still hash to the digest staged with it. The
/// fallback name stays reachable to the account that owns it, so a process
/// could rewrite the bytes in place without changing the file's identity.
fn verify_contents(file: &File, identity: &Identity) -> Result<()> {
    let mut file = file.try_clone()?;
    file.seek(SeekFrom::Start(0))?;
    let mut hasher = Sha256::new();
    let mut buffer = [0u8; 64 * 1024];
    loop {
        let read = file.read(&mut buffer)?;
        if read == 0 {
            break;
        }
        hasher.update(&buffer[..read]);
    }
    let digest = format!("{:x}", hasher.finalize());
    if digest != identity.sha256 {
        return Err(Error::Invalid(format!(
            "staging file content changed after it was staged: expected {}, found {}",
            identity.sha256, digest
        )));
    }
    Ok(())
}

pub(in crate::store::transaction) fn publish(mut staged: Staged, destination: &Path) -> Result<()> {
    let (parent, name) = parent(destination)?;
    let name = cstring(name)?;
    match staged.fallback.as_mut() {
        Some(staging) => {
            // The named fallback stays reachable to the account, so re-hash it
            // before linking. This only catches bytes changed before the check:
            // a writable descriptor for the same inode can still change them
            // afterwards.
            verify_contents(&staged.file, &staged.identity)?;
            // Publish the descriptor whose digest the journal records. Resolving the
            // private name again could promote an inode that replaced it; linkat both
            // binds the held descriptor and keeps the destination exclusive.
            let Some(source_name) = staging.name.clone() else {
                return Err(Error::Invalid("staging file already published".into()));
            };
            link_descriptor(&staged.file, &parent, &name)?;
            parent.sync_all()?;
            #[cfg(test)]
            super::faults::check_publish_link();
            if !reclaim(
                &staging.directory,
                destination,
                &source_name,
                staging.identity,
            )? {
                // `reclaim` recorded the conflict (or kept the entry because the
                // record name was taken) before putting the entry back, so cleanup
                // and recovery keep the replacement.
                return Err(Error::Invalid(format!(
                    "staging name {} no longer refers to the staged file; the conflict is recorded and the entry stays",
                    source_name.to_string_lossy()
                )));
            }
            staging.disarm();
            staging.directory.sync_all()?;
        }
        None => link_descriptor(&staged.file, &parent, &name)?,
    }
    parent.sync_all()?;
    Ok(())
}

pub(in crate::store::transaction) fn write_bytes(
    parent: &Path,
    owner: &str,
    bytes: &[u8],
    mode: u32,
) -> Result<Staged> {
    anonymous(parent, owner, mode, |file| {
        file.write_all(bytes)?;
        Ok(())
    })
}

/// Reclaim the staging leftovers a crash between creation and publication can
/// leave in a directory owned by `owner`. The identity each entry was listed
/// under is the one removal requires, so a name that changed hands between the
/// listing and the removal keeps its bytes and is reported as a conflict.
pub(in crate::store::transaction) fn remove_staging(
    directory: &File,
    path: &Path,
    owner: &str,
    recorded: &std::collections::BTreeSet<(u64, u64)>,
) -> Result<Cleanup> {
    restore_scratch(directory, path, owner)?;
    let mut cleanup = Cleanup {
        removed: Vec::new(),
        conflicts: Vec::new(),
    };
    for entry in super::entries_in(directory, path)? {
        let Some(name) = entry.file_name() else {
            continue;
        };
        if !staging_name(name, owner) {
            continue;
        }
        // Only an identity the journal recorded for this transaction proves the
        // entry is ours; anything else stays and is reported.
        let name = cstring(name)?;
        // The one ownership question every cleanup path asks: name shape,
        // recorded identity, regular-file type and a recorded conflict.
        match super::claim::entry(directory, path, &name, owner, recorded)? {
            // The identity the entry was listed under is the one removal
            // requires, so a name that changed hands keeps its bytes.
            super::claim::Ownership::Ours(identity) => {
                if !reclaim(directory, path, &name, identity)? {
                    cleanup.conflicts.push(entry);
                    continue;
                }
                cleanup.removed.push(entry);
            }
            super::claim::Ownership::Conflict => cleanup.conflicts.push(entry),
            super::claim::Ownership::Gone => continue,
        }
    }
    if !cleanup.removed.is_empty() {
        directory.sync_all()?;
    }
    Ok(cleanup)
}

/// Delete one verified child. A name that stopped being a regular file between
/// validation and removal is reported as `false` so the caller raises a conflict
/// instead of failing recovery with an opaque `EISDIR`.
pub(super) fn unlink(directory: &File, name: &CString) -> Result<bool> {
    // SAFETY: `name` is a single child of the verified workspace descriptor.
    if unsafe { libc::unlinkat(directory.as_raw_fd(), name.as_ptr(), 0) } != 0 {
        let error = std::io::Error::last_os_error();
        return match error.raw_os_error() {
            Some(libc::ENOENT) => Ok(true),
            Some(libc::EISDIR | libc::EPERM | libc::EACCES) => Ok(false),
            _ => Err(error.into()),
        };
    }
    Ok(true)
}

/// True when `name` is still a regular file reachable through the descriptor.
/// A name that cannot be inspected is reported as "not ours" instead of failing
/// recovery, so an unreadable entry becomes a conflict a person can clear.
pub(super) fn regular(directory: &File, name: &CString) -> Result<bool> {
    let mut status: libc::stat = unsafe { std::mem::zeroed() };
    // SAFETY: `name` is a single child of the verified workspace descriptor.
    if unsafe {
        libc::fstatat(
            directory.as_raw_fd(),
            name.as_ptr(),
            &mut status,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } != 0
    {
        let error = std::io::Error::last_os_error();
        return match error.raw_os_error() {
            Some(libc::ENOENT | libc::EACCES | libc::EPERM) => Ok(false),
            _ => Err(error.into()),
        };
    }
    Ok(status.st_mode & libc::S_IFMT == libc::S_IFREG)
}

#[cfg(test)]
fn check_staging_write(parent: &Path) -> Result<()> {
    super::faults::check_staging_write(parent)
}

#[cfg(test)]
fn check_staging_sync(parent: &Path) -> Result<()> {
    super::faults::check_staging_sync(parent)
}
#[cfg(test)]
mod tests;
