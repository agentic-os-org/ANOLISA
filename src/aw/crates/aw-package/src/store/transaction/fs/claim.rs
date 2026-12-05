//! One ownership rule for recovery: an entry is removed only when the
//! transaction can prove it owns it, and preserved when it cannot.

use super::staging::{remove_verified, staging_name};
use super::{cstring, opened};
use crate::store::{Error, Result};
use std::{
    ffi::{CString, OsStr},
    fs::File,
    io::{Read, Write},
    os::{fd::AsRawFd, unix::ffi::OsStrExt, unix::fs::MetadataExt},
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
/// Every cleanup path asks this one question. `recorded` holds the identities the
/// journal wrote down for this transaction's staging entries; an entry is only
/// ours when the identity found now is one of them, so a replacement that
/// already holds a generated name when recovery starts is preserved.
pub(in crate::store::transaction) fn entry(
    directory: &File,
    path: &Path,
    name: &CString,
    owner: &str,
    recorded: &std::collections::BTreeSet<(u64, u64)>,
) -> Result<Ownership> {
    if !staging_name(OsStr::from_bytes(name.as_bytes()), owner) {
        return Ok(Ownership::Conflict);
    }
    match lookup(directory, name)? {
        Lookup::Missing => Ok(Ownership::Gone),
        Lookup::Other => Ok(Ownership::Conflict),
        Lookup::Regular(observed) => {
            if conflicted(directory, path, name)? {
                return Ok(Ownership::Conflict);
            }
            Ok(if recorded.contains(&observed) {
                Ownership::Ours(observed)
            } else {
                Ownership::Conflict
            })
        }
    }
}

/// Whether a recorded identity still matches the directory at the path.
pub(in crate::store::transaction) fn identity_matches(
    actual: (u64, u64),
    expected: Option<(u64, u64)>,
) -> bool {
    // A workspace with content proves itself through its marker, so a missing
    // recorded identity is not a reason to refuse; an empty one cannot, and
    // `empty_workspace` keeps that path strict.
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
pub(super) const CONFLICT_PREFIX: &str = ".aw-conflict-";

pub(super) fn conflict_name(name: &CString) -> String {
    format!("{CONFLICT_PREFIX}{}", name.to_string_lossy())
}

/// Identity of the record written for `name`, when the file under `record` is
/// exactly that record: a regular file whose bytes are the entry name. Anything
/// else is another file that happens to carry the record name.
fn verified_record(
    directory: &File,
    record: &CString,
    name: &CString,
) -> Result<Option<(u64, u64)>> {
    let file = match opened(
        directory,
        OsStr::from_bytes(record.as_bytes()),
        libc::O_RDONLY,
        0,
    ) {
        Ok(file) => file,
        Err(_) => return Ok(None),
    };
    let metadata = file.metadata()?;
    if !metadata.is_file() {
        return Ok(None);
    }
    let mut bytes = Vec::new();
    file.take(4096).read_to_end(&mut bytes)?;
    if bytes != name.as_bytes() {
        return Ok(None);
    }
    Ok(Some((metadata.dev(), metadata.ino())))
}

/// Record that `name` changed hands. Returns whether a record for this name
/// exists afterwards. A record name occupied by another file is never taken
/// over or removed: the entry is preserved and the caller reports it, so one
/// unfinished record cannot stop recovery of the transactions behind it.
pub(super) fn record_conflict(directory: &File, path: &Path, name: &CString) -> Result<bool> {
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
            return Ok(verified_record(directory, &record, name)?.is_some());
        }
    };
    file.write_all(name.as_bytes())?;
    file.sync_all()?;
    directory.sync_all()?;
    Ok(true)
}

/// Retire the record once the entry is provably ours again. The record is
/// removed through the same identity check as any other entry, so a record name
/// that changed hands after the content check keeps its new occupant.
pub(super) fn retire_conflict(directory: &File, path: &Path, name: &CString) -> Result<()> {
    let record = cstring(OsStr::new(&conflict_name(name)))?;
    let Some(identity) = verified_record(directory, &record, name)? else {
        return Ok(());
    };
    let _removed = remove_verified(directory, path, &record, identity)?;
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
