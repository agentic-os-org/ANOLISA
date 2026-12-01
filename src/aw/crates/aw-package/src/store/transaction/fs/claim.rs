//! One ownership rule for recovery: an entry is removed only when the
//! transaction can prove it owns it, and preserved when it cannot.

use super::staging::{staging_name, unlink};
use super::{cstring, opened};
use crate::store::{Error, Result};
use std::{
    ffi::{CString, OsStr},
    fs::File,
    io::{Read, Write},
    os::{fd::AsRawFd, unix::ffi::OsStrExt},
    path::Path,
};

/// What recovery may do with an entry it found.
pub(in crate::store::transaction) enum Ownership {
    /// A regular file this transaction owns, with the identity that removal
    /// has to match.
    Ours((u64, u64)),
    /// Ownership cannot be established; the entry stays and is reported.
    Conflict,
    /// The name is gone, so there is nothing left to clean up.
    Gone,
}

/// What `directory` currently holds under `name`.
enum Lookup {
    Missing,
    Regular((u64, u64)),
    Other,
}

fn lookup(directory: &File, name: &CString) -> Result<Lookup> {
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
            Some(libc::ENOENT) => Ok(Lookup::Missing),
            Some(libc::EACCES | libc::EPERM) => Ok(Lookup::Other),
            _ => Err(error.into()),
        };
    }
    if status.st_mode & libc::S_IFMT != libc::S_IFREG {
        return Ok(Lookup::Other);
    }
    Ok(Lookup::Regular((
        status.st_dev as u64,
        status.st_ino as u64,
    )))
}

/// Decide whether the transaction owns the staging entry `name` in `directory`.
/// Every cleanup path asks this one question, so a recorded conflict, a name
/// another file took over and a non-regular entry all get the same answer.
pub(in crate::store::transaction) fn entry(
    directory: &File,
    path: &Path,
    name: &CString,
    owner: &str,
) -> Result<Ownership> {
    if !staging_name(OsStr::from_bytes(name.as_bytes()), owner) {
        return Ok(Ownership::Conflict);
    }
    match lookup(directory, name)? {
        Lookup::Missing => Ok(Ownership::Gone),
        Lookup::Other => Ok(Ownership::Conflict),
        Lookup::Regular(identity) => {
            if conflicted(directory, path, name)? {
                return Ok(Ownership::Conflict);
            }
            Ok(Ownership::Ours(identity))
        }
    }
}

/// Whether a recorded identity still matches the directory at the path. A
/// journal that recorded nothing places no restriction: the workspace marker
/// carries the ownership proof for a non-empty directory.
pub(in crate::store::transaction) fn identity_matches(
    actual: (u64, u64),
    expected: Option<(u64, u64)>,
) -> bool {
    expected.is_none_or(|recorded| recorded == actual)
}

/// Whether an empty directory may be retired. An empty directory holds no
/// proof of its own, so only a recorded identity that still matches says the
/// path belongs to this transaction; anything else stays and is reported.
pub(in crate::store::transaction) fn empty_workspace(
    actual: (u64, u64),
    expected: Option<(u64, u64)>,
) -> Ownership {
    match expected {
        Some(recorded) if recorded == actual => Ownership::Ours(actual),
        _ => Ownership::Conflict,
    }
}

/// Prefix of durable conflict records: a record names the staging entry that a
/// replacement took over, so cleanup and recovery keep that entry and report a
/// conflict instead of reclaiming it.
const CONFLICT_PREFIX: &str = ".aw-conflict-";

pub(super) fn conflict_name(name: &CString) -> String {
    format!("{CONFLICT_PREFIX}{}", name.to_string_lossy())
}

/// True when the file under `record` is exactly the record written for `name`:
/// a regular file whose bytes are the entry name. Anything else is another file
/// that happens to carry the record name, and is left alone.
fn record_is_ours(directory: &File, record: &CString, name: &CString) -> Result<bool> {
    let file = match opened(
        directory,
        OsStr::from_bytes(record.as_bytes()),
        libc::O_RDONLY,
        0,
    ) {
        Ok(file) => file,
        Err(_) => return Ok(false),
    };
    if !file.metadata()?.is_file() {
        return Ok(false);
    }
    let mut bytes = Vec::new();
    file.take(4096).read_to_end(&mut bytes)?;
    Ok(bytes == name.as_bytes())
}

/// Record that `name` changed hands. An existing record counts only when it is
/// the record written for this name; a record name occupied by another file is
/// reported, never taken over or removed.
pub(super) fn record_conflict(directory: &File, path: &Path, name: &CString) -> Result<()> {
    #[cfg(not(test))]
    let _ = path;
    #[cfg(test)]
    super::faults::check_conflict_record(path)?;
    let record = cstring(OsStr::new(&conflict_name(name)))?;
    let mut file = match opened(
        directory,
        OsStr::from_bytes(record.as_bytes()),
        libc::O_WRONLY | libc::O_CREAT | libc::O_EXCL,
        0o600,
    ) {
        Ok(file) => file,
        Err(error) => {
            if !matches!(&error, Error::Io(source) if source.raw_os_error() == Some(libc::EEXIST)) {
                return Err(error);
            }
            if record_is_ours(directory, &record, name)? {
                return Ok(());
            }
            return Err(Error::Invalid(format!(
                "conflict record {} is occupied by another file; leaving the entry in place",
                record.to_string_lossy()
            )));
        }
    };
    file.write_all(name.as_bytes())?;
    file.sync_all()?;
    directory.sync_all()?;
    Ok(())
}

/// Retire the record once the entry is provably ours again. A record name that
/// holds anything else stays where it is.
pub(super) fn retire_conflict(directory: &File, name: &CString) -> Result<()> {
    let record = cstring(OsStr::new(&conflict_name(name)))?;
    if record_is_ours(directory, &record, name)? && unlink(directory, &record)? {
        directory.sync_all()?;
    }
    Ok(())
}

/// True when a conflict was recorded for `name`, so it is not ours to reclaim.
/// Only a missing record counts as absence: an unreadable one leaves the entry
/// alone, because deleting on a failed lookup is how a replacement is lost.
pub(in crate::store::transaction) fn conflicted(
    directory: &File,
    path: &Path,
    name: &CString,
) -> Result<bool> {
    #[cfg(test)]
    super::faults::check_marker_lookup(path)?;
    let record = cstring(OsStr::new(&conflict_name(name)))?;
    let mut status: libc::stat = unsafe { std::mem::zeroed() };
    // SAFETY: record is one child of a live directory and status is writable.
    if unsafe {
        libc::fstatat(
            directory.as_raw_fd(),
            record.as_ptr(),
            &mut status,
            libc::AT_SYMLINK_NOFOLLOW,
        )
    } == 0
    {
        return Ok(true);
    }
    let error = std::io::Error::last_os_error();
    match error.raw_os_error() {
        Some(libc::ENOENT) => Ok(false),
        _ => Err(Error::Filesystem {
            operation: "look up a recorded staging conflict",
            path: path.to_owned(),
            source: error,
        }),
    }
}
