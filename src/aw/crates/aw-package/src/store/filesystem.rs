//! Owned-path validation and nonblocking installation locks.

use crate::store::{require, Result};
use aw_exec::PackageLock;
use std::{
    fs::{self, File, Metadata, OpenOptions},
    io::Write,
    os::{
        fd::AsRawFd,
        unix::fs::{MetadataExt, OpenOptionsExt},
    },
    path::{Component, Path},
};

/// Compare the size and timestamps of a held descriptor across a bounded read.
pub(super) fn unchanged(before: &Metadata, after: &Metadata) -> bool {
    before.len() == after.len()
        && before.mtime() == after.mtime()
        && before.mtime_nsec() == after.mtime_nsec()
        && before.ctime() == after.ctime()
        && before.ctime_nsec() == after.ctime_nsec()
}

/// Validate an absolute path without symbolic ancestors.
pub fn absolute(path: &Path) -> Result<()> {
    // Normalize separators before lstat: a trailing slash makes lstat follow a
    // final symlink, which would hide it from the ancestor check.
    let path = path.components().as_path();
    require(
        path.is_absolute() && !path.components().any(|p| matches!(p, Component::ParentDir)),
        format!("expected absolute path without '..': {}", path.display()),
    )?;
    for parent in path.ancestors() {
        require(
            !parent.is_symlink(),
            format!("symlink in installation path: {}", parent.display()),
        )?;
    }
    Ok(())
}

pub(crate) fn relative(path: &str) -> Result<()> {
    let mut parts = path.split('/');
    require(
        matches!(parts.next(), Some("bin" | "libexec" | "share"))
            && parts.all(|p| !matches!(p, "" | "." | "..")),
        format!("invalid payload path: {path}"),
    )
}

/// Validate the current user owns a directory without group/world write access.
pub fn owned_directory(path: &Path) -> Result<()> {
    absolute(path)?;
    let metadata = path.metadata()?;
    // SAFETY: geteuid reads the current effective identity without side effects.
    require(
        metadata.is_dir()
            && metadata.uid() == unsafe { libc::geteuid() }
            && metadata.mode() & 0o022 == 0,
        format!(
            "directory must be owned and not group/world writable: {}",
            path.display()
        ),
    )
}

/// Validate the owned parent of a prospective file.
pub fn parent(path: &Path) -> Result<()> {
    absolute(path)?;
    owned_directory(
        path.parent()
            .ok_or_else(|| crate::store::Error::Invalid("path has no parent".into()))?,
    )
}

/// Publish a private file without replacing an existing destination.
pub fn write_private(path: &Path, bytes: &[u8]) -> Result<()> {
    write_private_using(path, |file| file.write_all(bytes))
}

fn write_private_using(
    path: &Path,
    write: impl FnOnce(&mut File) -> std::io::Result<()>,
) -> Result<()> {
    let parent = path
        .parent()
        .ok_or_else(|| crate::store::Error::Invalid("path has no parent".into()))?;
    let mut file = tempfile::NamedTempFile::new_in(parent)?;
    write(file.as_file_mut())?;
    file.persist_noclobber(path).map_err(|error| error.error)?;
    Ok(())
}

/// Acquire a nonblocking exclusive installation lock.
#[cfg(test)]
pub fn lock(prefix: &Path) -> Result<PackageLock> {
    lock_using(prefix, |file, path| lock_file(file, path, libc::LOCK_EX))
}

#[cfg(test)]
fn lock_using(
    prefix: &Path,
    acquire: impl FnOnce(File, &Path) -> Result<PackageLock>,
) -> Result<PackageLock> {
    let path = prefix.join(".local-install.lock");
    match OpenOptions::new()
        .read(true)
        .write(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)
    {
        Ok(file) => acquire(file, &path),
        Err(error) if error.kind() == std::io::ErrorKind::NotFound => {
            // Acquire and validate privately; publish only after all setup can succeed.
            let temporary = tempfile::NamedTempFile::new_in(prefix)?;
            let held = acquire(temporary.as_file().try_clone()?, temporary.path())?;
            fs::hard_link(temporary.path(), &path)?;
            Ok(held)
        }
        Err(error) => Err(error.into()),
    }
}

/// Acquire an existing shared installation lock without creating it.
pub fn shared_lock(prefix: &Path) -> Result<PackageLock> {
    absolute(prefix)?;
    let path = prefix.join(".local-install.lock");
    let file = OpenOptions::new()
        .read(true)
        .custom_flags(libc::O_NOFOLLOW)
        .open(&path)?;
    lock_file(file, &path, libc::LOCK_SH)
}

fn lock_file(file: File, path: &Path, operation: i32) -> Result<PackageLock> {
    // SAFETY: the file descriptor is owned and remains open throughout flock.
    if unsafe { libc::flock(file.as_raw_fd(), operation | libc::LOCK_NB) } != 0 {
        return Err(std::io::Error::last_os_error().into());
    }
    let file = PackageLock::from_locked(file);
    let held = file.metadata()?;
    let current = fs::symlink_metadata(path)?;
    require(
        current.is_file() && held.ino() == current.ino() && held.dev() == current.dev(),
        "installation lock changed; retry with the current prefix",
    )?;
    Ok(file)
}

/// Open a regular metadata file without following symbolic links.
#[cfg(test)]
pub fn safe_file(path: &Path) -> Result<File> {
    crate::store::database::safe_file(path)
}

/// Verify an owned payload against its recorded digest, mode and remaining byte budget.
pub fn verify_payload_file(
    path: &Path,
    expected: &crate::store::Payload,
    budget: &mut u64,
) -> Result<()> {
    crate::store::open_bundle::verify(path, expected, budget)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::{os::unix::fs::symlink, path::PathBuf};

    #[test]
    fn trailing_separators_do_not_hide_final_or_ancestor_symlinks() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().canonicalize().unwrap();
        let real = root.join("real");
        fs::create_dir_all(real.join("child")).unwrap();
        let link = root.join("link");
        symlink(&real, &link).unwrap();
        for suffix in ["", "/", "///", "/.", "/./", "/child", "/child/", "/missing"] {
            let path = PathBuf::from(format!("{}{suffix}", link.display()));
            let error = absolute(&path).unwrap_err();
            assert!(error.to_string().contains("symlink in installation path"));
        }
    }

    #[test]
    fn absolute_paths_preserve_directory_and_parent_traversal_rules() {
        let directory = tempfile::tempdir().unwrap();
        let root = directory.path().canonicalize().unwrap();
        fs::create_dir(root.join("real")).unwrap();
        for suffix in ["", "/", "///", "/.", "/./", "/real//.", "/missing"] {
            let path = PathBuf::from(format!("{}{suffix}", root.display()));
            absolute(&path).unwrap();
        }
        absolute(Path::new("/")).unwrap();
        for path in [
            root.join(".."),
            root.join("real/../real"),
            PathBuf::from("real/"),
        ] {
            let error = absolute(&path).unwrap_err();
            assert!(error
                .to_string()
                .contains("expected absolute path without '..'"));
        }
    }

    #[test]
    fn failed_lock_acquisition_or_validation_leaves_no_published_lock() {
        let target = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../target/package-fixtures");
        fs::create_dir_all(&target).unwrap();
        for after_acquire in [false, true] {
            let directory = tempfile::tempdir_in(&target).unwrap();
            let result = lock_using(directory.path(), |file, path| {
                if after_acquire {
                    let _held = lock_file(file, path, libc::LOCK_EX)?;
                    Err(std::io::Error::from_raw_os_error(libc::EIO).into())
                } else {
                    // LOCK_NB without a lock operation makes the real flock fail.
                    lock_file(file, path, 0)
                }
            });
            assert!(
                matches!(result, Err(crate::store::Error::Io(error)) if error.raw_os_error() == Some(if after_acquire { libc::EIO } else { libc::EINVAL }))
            );
            assert_eq!(fs::read_dir(directory.path()).unwrap().count(), 0);
            let held = lock(directory.path()).unwrap();
            assert_eq!(
                held.metadata().unwrap().ino(),
                directory
                    .path()
                    .join(".local-install.lock")
                    .metadata()
                    .unwrap()
                    .ino()
            );
        }
    }

    #[test]
    fn failed_private_write_leaves_no_config_and_allows_retry() {
        let target = Path::new(env!("CARGO_MANIFEST_DIR")).join("../../target/package-fixtures");
        fs::create_dir_all(&target).unwrap();
        let directory = tempfile::tempdir_in(target).unwrap();
        let path = directory.path().join("aw.yaml");
        let result = write_private_using(&path, |file| {
            file.write_all(b"partial YAML")?;
            Err(std::io::Error::from_raw_os_error(libc::ENOSPC))
        });
        assert!(
            matches!(result, Err(crate::store::Error::Io(error)) if error.raw_os_error() == Some(libc::ENOSPC))
        );
        assert!(!path.exists());
        assert_eq!(fs::read_dir(directory.path()).unwrap().count(), 0);
        write_private(&path, b"complete YAML").unwrap();
        assert_eq!(fs::read(&path).unwrap(), b"complete YAML");
    }
}
