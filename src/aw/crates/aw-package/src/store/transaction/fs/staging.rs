//! Fallback staging keeps a private name until publication so recovery can reclaim it.

use super::{cstring, directory, from_metadata, link_descriptor, opened, parent, Identity};
use crate::store::{Error, Result};
use sha2::{Digest, Sha256};
use std::{
    ffi::{CString, OsStr},
    fs::File,
    io::Write,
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
pub(super) fn staging_name(name: &OsStr, owner: &str) -> bool {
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
        let Some(name) = &self.name else {
            return;
        };
        if !names_identity(&self.directory, name, self.identity) {
            // Removing a replaced name would destroy an unrelated entry; it stays.
            return;
        }
        // SAFETY: name is one child of the anchored directory; unlinkat never follows symlinks.
        let _ = unsafe { libc::unlinkat(self.directory.as_raw_fd(), name.as_ptr(), 0) };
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

pub(in crate::store::transaction) fn publish(mut staged: Staged, destination: &Path) -> Result<()> {
    let (parent, name) = parent(destination)?;
    let name = cstring(name)?;
    match staged.fallback.as_mut() {
        Some(staging) => {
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
            if !names_identity(&staging.directory, &source_name, staging.identity) {
                // Keep the replaced entry for the caller's report instead of
                // deleting somebody else's file.
                return Err(Error::Invalid(format!(
                    "staging name {} no longer refers to the staged file; leaving it in place",
                    source_name.to_string_lossy()
                )));
            }
            staging.disarm();
            // SAFETY: the name is one child of the live anchored directory and
            // still refers to the inode just published.
            if unsafe { libc::unlinkat(staging.directory.as_raw_fd(), source_name.as_ptr(), 0) }
                != 0
            {
                return Err(std::io::Error::last_os_error().into());
            }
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

/// Remove the staging leftovers a crash between creation and publication can
/// leave in a directory owned by `owner`. Names owned by anything else stay.
pub(in crate::store::transaction) fn remove_staging(
    directory: &File,
    path: &Path,
    owner: &str,
) -> Result<Vec<PathBuf>> {
    let mut removed = Vec::new();
    for entry in super::entries_in(directory, path)? {
        let Some(name) = entry.file_name() else {
            continue;
        };
        if !staging_name(name, owner) {
            continue;
        }
        let name = cstring(name)?;
        // A symlink, FIFO or directory that copies the generated name is not a
        // staging file; leave it for the caller's conflict report.
        if !regular(directory, &name)? {
            continue;
        }
        // SAFETY: name is one child of the verified directory; unlinkat never follows symlinks.
        if unsafe { libc::unlinkat(directory.as_raw_fd(), name.as_ptr(), 0) } != 0 {
            match std::io::Error::last_os_error().raw_os_error() {
                Some(libc::ENOENT) => {}
                // A directory shaped like a staging name is left for the caller's
                // conflict report instead of aborting recovery.
                Some(libc::EISDIR | libc::EPERM | libc::EACCES) => continue,
                _ => return Err(std::io::Error::last_os_error().into()),
            }
        }
        removed.push(entry);
    }
    if !removed.is_empty() {
        directory.sync_all()?;
    }
    Ok(removed)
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
mod tests {
    use super::super::{
        after_publishing_link, fail_staging_sync, fail_staging_write, fail_tmpfile,
    };
    use super::*;
    use std::os::fd::AsRawFd;

    fn staging_directory() -> (tempfile::TempDir, PathBuf) {
        let root = tempfile::tempdir_in("/tmp").expect("tempdir");
        let parent = root.path().join("staging");
        std::fs::create_dir_all(&parent).expect("staging directory");
        (root, parent)
    }

    fn entries(parent: &Path) -> Vec<PathBuf> {
        std::fs::read_dir(parent)
            .expect("list staging directory")
            .map(|entry| entry.expect("entry").path())
            .collect()
    }

    #[test]
    fn anonymous_staging_falls_back_when_tmpfile_is_unsupported() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let staged = write_bytes(&parent, "txn", b"fallback payload", 0o644)
            .expect("staging must fall back");
        assert_eq!(staged.identity.mode, 0o644);
        assert_eq!(
            staged.identity.sha256,
            format!("{:x}", Sha256::digest(b"fallback payload"))
        );
        assert_eq!(
            std::fs::read_to_string(format!("/proc/self/fd/{}", staged.file.as_raw_fd()))
                .expect("read staged bytes"),
            "fallback payload"
        );
        publish(staged, &parent.join("published")).expect("publish must move the staged file");
        assert_eq!(
            std::fs::read(parent.join("published")).expect("published bytes"),
            b"fallback payload"
        );
        assert_eq!(
            entries(&parent),
            vec![parent.join("published")],
            "staging file must leave no residue behind"
        );
    }

    #[test]
    fn dropping_an_unpublished_staged_file_removes_the_private_name() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let staged = write_bytes(&parent, "txn", b"payload", 0o644).expect("staging");
        assert_eq!(entries(&parent).len(), 1);
        drop(staged);
        assert!(entries(&parent).is_empty());
    }

    #[test]
    fn a_failing_write_removes_the_named_staging_file() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let error = anonymous(&parent, "txn", 0o644, |file| {
            file.write_all(b"partial")?;
            Err(Error::Io(std::io::Error::from_raw_os_error(libc::ENOSPC)))
        })
        .expect_err("the staging write must fail");
        assert!(matches!(error, Error::Io(error) if error.raw_os_error() == Some(libc::ENOSPC)));
        assert!(
            entries(&parent).is_empty(),
            "no named staging file may remain"
        );
    }

    #[test]
    fn an_injected_write_failure_removes_the_named_staging_file() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let _write = fail_staging_write(&parent);
        assert!(write_bytes(&parent, "txn", b"payload", 0o644).is_err());
        assert!(
            entries(&parent).is_empty(),
            "no named staging file may remain"
        );
    }

    #[test]
    fn an_injected_sync_failure_removes_the_named_staging_file() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let _sync = fail_staging_sync(&parent);
        assert!(write_bytes(&parent, "txn", b"payload", 0o644).is_err());
        assert!(
            entries(&parent).is_empty(),
            "no named staging file may remain"
        );
    }

    #[test]
    fn staging_name_rejects_field_spellings_the_writer_never_emits() {
        let owner = "transaction";
        let name = |rest: &str| std::ffi::OsString::from(format!("{STAGING_PREFIX}{owner}-{rest}"));
        assert!(staging_name(&name("1-0"), owner));
        assert!(staging_name(
            &name("4294967295-18446744073709551615"),
            owner
        ));
        assert!(!staging_name(&name("01-2"), owner));
        assert!(!staging_name(&name("1-02"), owner));
        assert!(!staging_name(&name("4294967296-1"), owner));
        assert!(!staging_name(&name("1-18446744073709551616"), owner));
        assert!(!staging_name(&name("+1-2"), owner));
        assert!(!staging_name(&name("-1-2"), owner));
        assert!(!staging_name(&name("1-2-3"), owner));
    }

    #[test]
    fn staging_name_requires_the_complete_generated_format() {
        assert!(staging_name(OsStr::new(".aw-staging-txn-1-0"), "txn"));
        assert!(staging_name(OsStr::new(".aw-staging-txn-42-17"), "txn"));
        assert!(!staging_name(OsStr::new(".aw-staging-txn-notes"), "txn"));
        assert!(!staging_name(OsStr::new(".aw-staging-txn-1"), "txn"));
        assert!(!staging_name(OsStr::new(".aw-staging-txn-1-2-3"), "txn"));
        assert!(!staging_name(OsStr::new(".aw-staging-txn--1"), "txn"));
        assert!(!staging_name(OsStr::new(".aw-staging-other-1-0"), "txn"));
    }

    #[test]
    fn generated_staging_names_are_recognised_by_the_parser() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let staged = write_bytes(&parent, "txn", b"payload", 0o644).expect("staging");
        let names: Vec<_> = entries(&parent)
            .into_iter()
            .filter_map(|path| path.file_name().map(|name| name.to_os_string()))
            .collect();
        assert_eq!(names.len(), 1, "one staging file");
        assert!(
            staging_name(&names[0], "txn"),
            "the writer must emit a name the parser accepts: {:?}",
            names[0]
        );
        assert_eq!(staged_name("txn", 1, 2), format!("{STAGING_PREFIX}txn-1-2"));
        drop(staged);
    }

    #[test]
    fn unreadable_staging_names_are_left_for_the_conflict_report() {
        let (_root, parent) = staging_directory();
        let owned = parent.join(format!("{STAGING_PREFIX}txn-1-0"));
        std::fs::write(&owned, b"leftover").expect("owned staging file");
        let link = parent.join(format!("{STAGING_PREFIX}txn-2-0"));
        std::os::unix::fs::symlink(&owned, &link).expect("staging link");
        let directory = std::fs::File::open(&parent).expect("staging directory");
        let removed = remove_staging(&directory, &parent, "txn").expect("reclaim staging");
        assert_eq!(removed, vec![owned.clone()]);
        assert!(
            std::fs::symlink_metadata(&link).is_ok(),
            "a non-regular name must be left behind"
        );
        assert!(!owned.exists());
    }
    #[test]
    fn remove_staging_reclaims_only_names_owned_by_the_transaction() {
        let (_root, parent) = staging_directory();
        let owned = parent.join(format!("{STAGING_PREFIX}txn-1-0"));
        let other = parent.join(format!("{STAGING_PREFIX}other-1-0"));
        let payload = parent.join("file-0-new");
        std::fs::write(&owned, b"leftover").expect("owned staging file");
        std::fs::write(&other, b"other").expect("other staging file");
        std::fs::write(&payload, b"payload").expect("payload file");
        let directory = std::fs::File::open(&parent).expect("staging directory");
        let removed = remove_staging(&directory, &parent, "txn").expect("reclaim staging");
        assert_eq!(removed, vec![owned]);
        assert!(other.exists(), "unrelated staging names must stay");
        assert!(payload.exists(), "payload files must stay");
    }

    #[test]
    fn publish_never_promotes_a_file_that_replaced_the_staging_name() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
        let names = entries(&parent);
        assert_eq!(names.len(), 1, "one staging name");
        // Replace the private name with a different inode; only the descriptor the
        // digest was computed from still refers to the staged file.
        let intruder = parent.join("intruder");
        std::fs::write(&intruder, b"foreign bytes").expect("intruder");
        std::fs::rename(&intruder, &names[0]).expect("replace staging name");
        let destination = parent.join("published");
        publish(staged, &destination).expect_err("must not publish a replaced name");
        assert!(!destination.exists(), "nothing is published");
        assert_eq!(
            std::fs::read(&names[0]).expect("replaced name survives"),
            b"foreign bytes"
        );
    }

    #[test]
    fn publish_retains_a_staging_name_that_changed_hands_after_linking() {
        let (_root, parent) = staging_directory();
        let _fault = fail_tmpfile();
        let staged = write_bytes(&parent, "txn", b"staged bytes", 0o644).expect("staged");
        let names = entries(&parent);
        assert_eq!(names.len(), 1, "one staging name");
        let name = names[0].clone();
        let hook_parent = parent.clone();
        let hook_name = name.clone();
        let _hook = after_publishing_link(move || {
            let intruder = hook_parent.join("intruder");
            std::fs::write(&intruder, b"foreign bytes").expect("intruder");
            std::fs::rename(&intruder, &hook_name).expect("replace staging name");
        });
        let error = publish(staged, &parent.join("published")).expect_err("must report the swap");
        assert!(
            format!("{error}").contains("no longer refers to the staged file"),
            "unexpected error: {error}"
        );
        assert_eq!(
            std::fs::read(parent.join("published")).expect("published bytes"),
            b"staged bytes"
        );
        assert_eq!(
            std::fs::read(&name).expect("retained name"),
            b"foreign bytes"
        );
    }
}
