use std::ffi::{OsStr, OsString};
use std::io::Write;
use std::os::fd::{AsFd, AsRawFd, BorrowedFd, FromRawFd, OwnedFd};
use std::path::Path;

use anyhow::Context;
use nix::errno::Errno;
use nix::fcntl::{open, openat, AtFlags, OFlag};
use nix::sys::stat::{fstat, fstatat, Mode};
use nix::unistd::{unlinkat, UnlinkatFlags};
use tracing::warn;

const MAX_ACQUIRE_ATTEMPTS: usize = 8;

/// Lockfile holder: holds file handle + flock lock and removes the lockfile
/// while still holding the exclusive lock on clean drop.
#[derive(Debug)]
pub(crate) struct LockfileHolder {
    _file: std::fs::File,
    parent_fd: OwnedFd,
    file_name: OsString,
    identity: (u64, u64),
}

fn stat_regular_lockfile_at(
    parent_fd: BorrowedFd<'_>,
    file_name: &OsStr,
    lockfile_path: &Path,
) -> anyhow::Result<Option<(u64, u64)>> {
    match fstatat(
        Some(parent_fd.as_raw_fd()),
        file_name,
        AtFlags::AT_SYMLINK_NOFOLLOW,
    ) {
        Ok(st) if (st.st_mode & libc::S_IFMT) == libc::S_IFLNK => {
            anyhow::bail!(
                "Failed to open lockfile {:?}: refusing to follow symlink",
                lockfile_path
            );
        }
        Ok(st) if (st.st_mode & libc::S_IFMT) != libc::S_IFREG => {
            anyhow::bail!("Lockfile path {:?} is not a regular file", lockfile_path);
        }
        Ok(st) => Ok(Some((st.st_dev, st.st_ino))),
        Err(Errno::ENOENT) => Ok(None),
        Err(e) => Err(std::io::Error::from(e))
            .with_context(|| format!("Failed to inspect lockfile: {:?}", lockfile_path)),
    }
}

impl Drop for LockfileHolder {
    fn drop(&mut self) {
        // Unlink while `self._file` still holds the exclusive `flock`, and only if the
        // path still resolves without following symlinks to our exact locked inode.
        if stat_regular_lockfile_at(
            self.parent_fd.as_fd(),
            self.file_name.as_os_str(),
            Path::new(""),
        )
        .ok()
        .flatten()
            == Some(self.identity)
        {
            let _ = unlinkat(
                Some(self.parent_fd.as_raw_fd()),
                self.file_name.as_os_str(),
                UnlinkatFlags::NoRemoveDir,
            );
        }
    }
}

/// Acquire lockfile and perform crash detection.
///
/// - lockfile does not exist → normal startup (first or reboot)
/// - lockfile exists and lock acquired → last crash (process died, kernel released flock, but file remained)
/// - lockfile exists and lock acquisition failed → another instance is running, reject startup
pub(crate) fn acquire(lockfile_path: &Path) -> anyhow::Result<LockfileHolder> {
    acquire_with_hook(lockfile_path, |_, _, _| {})
}

fn acquire_with_hook<F>(
    lockfile_path: &Path,
    mut after_open_before_flock: F,
) -> anyhow::Result<LockfileHolder>
where
    F: FnMut(usize, BorrowedFd<'_>, &OsStr),
{
    let file_name = lockfile_path
        .file_name()
        .with_context(|| format!("Lockfile path has no file name: {:?}", lockfile_path))?
        .to_os_string();
    let parent = lockfile_path
        .parent()
        .filter(|p| !p.as_os_str().is_empty())
        .unwrap_or_else(|| Path::new("."));

    // Ensure lockfile directory exists (systemd RuntimeDirectory manages, but fallback creates).
    // A live symlinked state directory (e.g. provisioned `/var/lib/ws-ckpt -> /var/lib/ws-ckpt.real`)
    // is tolerated per `docs/design/review-decisions.md`, while a dangling state-directory symlink
    // fails here; `O_NOFOLLOW` is enforced strictly on the lockfile entry itself below.
    std::fs::create_dir_all(parent)
        .with_context(|| format!("Failed to create lockfile directory: {:?}", parent))?;

    let parent_fd = {
        let raw = open(
            parent,
            OFlag::O_RDONLY | OFlag::O_DIRECTORY | OFlag::O_CLOEXEC,
            Mode::empty(),
        )
        .map_err(std::io::Error::from)
        .with_context(|| format!("Failed to open lockfile directory: {:?}", parent))?;
        // SAFETY: `open` just returned a newly created owned file descriptor.
        unsafe { OwnedFd::from_raw_fd(raw) }
    };

    for attempt in 0..MAX_ACQUIRE_ATTEMPTS {
        let lockfile_existed =
            stat_regular_lockfile_at(parent_fd.as_fd(), file_name.as_os_str(), lockfile_path)?
                .is_some();

        let raw_fd = openat(
            Some(parent_fd.as_raw_fd()),
            file_name.as_os_str(),
            OFlag::O_CREAT
                | OFlag::O_WRONLY
                | OFlag::O_NOFOLLOW
                | OFlag::O_CLOEXEC
                | OFlag::O_NONBLOCK,
            Mode::from_bits_truncate(0o600),
        )
        .map_err(|e| match e {
            Errno::ELOOP => anyhow::anyhow!(
                "Failed to open lockfile {:?}: refusing to follow symlink",
                lockfile_path
            ),
            other => anyhow::Error::new(std::io::Error::from(other))
                .context(format!("Failed to open lockfile: {:?}", lockfile_path)),
        })?;
        // SAFETY: `openat` just returned a newly created owned file descriptor.
        let mut file = unsafe { std::fs::File::from_raw_fd(raw_fd) };
        let fd = file.as_raw_fd();

        // Verify the opened descriptor is a regular file before flock() and set_len(0).
        let open_st = fstat(fd)
            .map_err(std::io::Error::from)
            .with_context(|| format!("fstat failed on lockfile: {:?}", lockfile_path))?;
        if (open_st.st_mode & libc::S_IFMT) != libc::S_IFREG {
            anyhow::bail!("Lockfile path {:?} is not a regular file", lockfile_path);
        }

        after_open_before_flock(attempt, parent_fd.as_fd(), file_name.as_os_str());

        loop {
            // SAFETY: `fd` is a valid open file descriptor owned by `file`.
            if unsafe { libc::flock(fd, libc::LOCK_EX | libc::LOCK_NB) } == 0 {
                break;
            }
            let err = std::io::Error::last_os_error();
            match err.kind() {
                std::io::ErrorKind::Interrupted => continue,
                std::io::ErrorKind::WouldBlock => anyhow::bail!(
                    "Another ws-ckpt daemon instance is running (lockfile {:?} is locked)",
                    lockfile_path
                ),
                _ => return Err(err).with_context(|| format!("flock failed: {:?}", lockfile_path)),
            }
        }

        let fd_st = fstat(fd)
            .map_err(std::io::Error::from)
            .with_context(|| format!("fstat failed on lockfile: {:?}", lockfile_path))?;
        if (fd_st.st_mode & libc::S_IFMT) != libc::S_IFREG {
            anyhow::bail!("Lockfile path {:?} is not a regular file", lockfile_path);
        }
        if fd_st.st_nlink == 0 {
            continue;
        }
        if stat_regular_lockfile_at(parent_fd.as_fd(), file_name.as_os_str(), lockfile_path)?
            != Some((fd_st.st_dev, fd_st.st_ino))
        {
            continue;
        }

        // Lock acquired on verified live inode.
        if lockfile_existed {
            warn!(
                "Detected unclean shutdown (lockfile {:?} present from previous run)",
                lockfile_path
            );
        }

        // Write current PID
        file.set_len(0)?;
        write!(file, "{}", std::process::id())?;
        file.sync_all()?;

        return Ok(LockfileHolder {
            _file: file,
            parent_fd,
            file_name,
            identity: (fd_st.st_dev, fd_st.st_ino),
        });
    }

    anyhow::bail!(
        "Failed to acquire stable lockfile {:?} after {} attempts (concurrent unlink/replacement race)",
        lockfile_path,
        MAX_ACQUIRE_ATTEMPTS
    )
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::MetadataExt;

    #[test]
    fn acquire_fresh_succeeds() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        let holder = acquire(&path).unwrap();
        let content = std::fs::read_to_string(&path).unwrap();
        assert_eq!(content, format!("{}", std::process::id()));
        drop(holder);
        assert!(
            !path.exists(),
            "clean drop must unlink lockfile while holding flock"
        );
    }

    #[test]
    fn acquire_after_crash_succeeds() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        std::fs::write(&path, "99999").unwrap();
        let holder = acquire(&path).unwrap();
        let content = std::fs::read_to_string(&path).unwrap();
        assert_eq!(content, format!("{}", std::process::id()));
        drop(holder);
    }

    #[test]
    fn double_acquire_fails() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        let _holder = acquire(&path).unwrap();
        let err = acquire(&path).unwrap_err();
        assert!(
            format!("{}", err).contains("Another"),
            "expected 'Another instance' error, got: {}",
            err
        );
    }

    #[test]
    fn acquire_creates_parent_dir() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("subdir").join("ws-ckpt.lock");
        let _holder = acquire(&path).unwrap();
        assert!(path.exists());
    }

    #[test]
    fn acquire_rejects_symlink_and_preserves_target() {
        let dir = tempfile::tempdir().unwrap();
        let target = dir.path().join("target.txt");
        std::fs::write(&target, "do-not-truncate").unwrap();
        let link = dir.path().join("ws-ckpt.lock");
        std::os::unix::fs::symlink(&target, &link).unwrap();

        let err = acquire(&link).unwrap_err();
        assert!(
            format!("{err:#}").contains("Failed to open lockfile"),
            "expected open failure on symlink, got: {err:#}"
        );
        assert_eq!(
            std::fs::read_to_string(&target).unwrap(),
            "do-not-truncate",
            "symlink target must not be truncated or overwritten"
        );
    }

    #[test]
    fn acquire_rejects_dangling_symlink_at_lockfile() {
        let dir = tempfile::tempdir().unwrap();
        let dangling = dir.path().join("dangling.lock");
        std::os::unix::fs::symlink(dir.path().join("does-not-exist"), &dangling).unwrap();

        let err = acquire(&dangling).unwrap_err();
        assert!(
            format!("{err:#}").contains("symlink"),
            "expected dangling symlink rejection, got: {err:#}"
        );
    }

    #[test]
    fn acquire_sets_owner_only_mode() {
        use std::os::unix::fs::PermissionsExt;

        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        let _holder = acquire(&path).unwrap();
        let mode = std::fs::metadata(&path).unwrap().permissions().mode() & 0o777;
        assert_eq!(
            mode & 0o077,
            0,
            "lockfile should not grant group/other access: {mode:o}"
        );
    }

    #[test]
    fn acquire_recovers_from_unlinked_inode_race() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        let mut attempts_seen = 0usize;

        let holder = acquire_with_hook(&path, |attempt, parent_fd, name| {
            attempts_seen += 1;
            if attempt == 0 {
                // Simulate a shutting-down daemon unlinking the lockfile after
                // we opened it and before we acquired flock.
                unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    name,
                    UnlinkatFlags::NoRemoveDir,
                )
                .unwrap();
            }
        })
        .unwrap();

        assert_eq!(
            attempts_seen, 2,
            "must retry once after unlinked inode race"
        );
        let path_meta = std::fs::symlink_metadata(&path).unwrap();
        let fd_meta = holder._file.metadata().unwrap();
        assert_eq!(
            (path_meta.dev(), path_meta.ino()),
            (fd_meta.dev(), fd_meta.ino()),
            "acquired lockfile fd must match the live inode on disk"
        );
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            format!("{}", std::process::id())
        );
        // Second acquire must fail while the recovered lock is held.
        assert!(acquire(&path).is_err());
        drop(holder);
        assert!(!path.exists());
    }

    #[test]
    fn acquire_recovers_from_replaced_inode_race() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        let mut attempts_seen = 0usize;

        let holder = acquire_with_hook(&path, |attempt, parent_fd, name| {
            attempts_seen += 1;
            if attempt == 0 {
                // Replace the lockfile inode between openat and flock.
                unlinkat(
                    Some(parent_fd.as_raw_fd()),
                    name,
                    UnlinkatFlags::NoRemoveDir,
                )
                .unwrap();
                std::fs::write(&path, "stale-replacement").unwrap();
            }
        })
        .unwrap();

        assert_eq!(attempts_seen, 2);
        let path_meta = std::fs::symlink_metadata(&path).unwrap();
        let fd_meta = holder._file.metadata().unwrap();
        assert_eq!(
            (path_meta.dev(), path_meta.ino()),
            (fd_meta.dev(), fd_meta.ino())
        );
        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            format!("{}", std::process::id())
        );
    }

    #[test]
    fn acquire_fails_cleanly_when_retry_budget_exhausted() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        let mut attempts_seen = 0usize;

        let err = acquire_with_hook(&path, |_attempt, parent_fd, name| {
            attempts_seen += 1;
            unlinkat(
                Some(parent_fd.as_raw_fd()),
                name,
                UnlinkatFlags::NoRemoveDir,
            )
            .unwrap();
        })
        .unwrap_err();

        assert_eq!(attempts_seen, MAX_ACQUIRE_ATTEMPTS);
        assert!(
            format!("{err:#}").contains("attempts"),
            "expected retry-budget error, got: {err:#}"
        );
    }

    #[test]
    fn drop_preserves_externally_replaced_lockfile() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("ws-ckpt.lock");
        let holder = acquire(&path).unwrap();

        // Externally replace the lockfile with a different inode.
        std::fs::remove_file(&path).unwrap();
        std::fs::write(&path, "new-owner").unwrap();

        drop(holder);

        assert_eq!(
            std::fs::read_to_string(&path).unwrap(),
            "new-owner",
            "drop must not unlink an inode that does not match its locked identity"
        );
    }

    #[test]
    fn acquire_tolerates_live_symlink_state_dir_and_rejects_dangling_state_dir() {
        let dir = tempfile::tempdir().unwrap();
        let real_state = dir.path().join("ws-ckpt.real");
        std::fs::create_dir(&real_state).unwrap();
        let link_state = dir.path().join("ws-ckpt");
        std::os::unix::fs::symlink(&real_state, &link_state).unwrap();

        let lock_via_link = link_state.join("daemon.lock");
        let lock_via_real = real_state.join("daemon.lock");

        let holder = acquire(&lock_via_link).unwrap();
        assert_eq!(
            std::fs::read_to_string(&lock_via_real).unwrap(),
            format!("{}", std::process::id())
        );
        // Singleton exclusion holds across both symlinked and canonical state paths.
        let err = acquire(&lock_via_real).unwrap_err();
        assert!(
            format!("{err:#}").contains("Another"),
            "expected 'Another instance' error across real path, got: {err:#}"
        );
        drop(holder);
        assert!(!lock_via_real.exists());
        assert!(link_state
            .symlink_metadata()
            .unwrap()
            .file_type()
            .is_symlink());
        assert!(real_state.is_dir());

        // Dangling state-directory symlink must fail startup cleanly.
        let dangling_state = dir.path().join("ws-ckpt-dangling");
        std::os::unix::fs::symlink(dir.path().join("missing-target"), &dangling_state).unwrap();
        assert!(acquire(&dangling_state.join("daemon.lock")).is_err());
    }
}
