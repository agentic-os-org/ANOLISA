//! Shared locking and atomic publication for native settings and plugins.

use crate::Result;
use std::{
    ffi::CStr,
    fs,
    os::{
        fd::AsRawFd,
        unix::fs::{MetadataExt, OpenOptionsExt},
    },
    path::Path,
    sync::atomic::{AtomicBool, Ordering},
};

pub(crate) struct InstallationLock(fs::File);

impl Drop for InstallationLock {
    fn drop(&mut self) {
        // An unrelated concurrent fork may retain the descriptor until exec.
        // SAFETY: the owned file keeps the locked descriptor valid through Drop.
        let _ = unsafe { libc::flock(self.0.as_raw_fd(), libc::LOCK_UN) };
    }
}

pub(crate) fn installation_lock(directory: &Path, adapter: &str) -> Result<InstallationLock> {
    let lock = fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_NONBLOCK)
        .open(directory.join(".aw-install.lock"))?;
    let stat = lock.metadata()?;
    // SAFETY: geteuid reads identity; flock applies only to the owned descriptor.
    if !stat.is_file()
        || stat.uid() != unsafe { libc::geteuid() }
        || stat.mode() & 0o777 != 0o600
        || stat.nlink() != 1
        || unsafe { libc::flock(lock.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0
    {
        return Err(format!("{adapter} AW installation lock is unsafe or already held").into());
    }
    Ok(InstallationLock(lock))
}

pub(crate) fn check_cancelled(cancelled: &AtomicBool) -> Result<()> {
    if cancelled.load(Ordering::Acquire) {
        return Err(aw_exec::Error::Cancelled.into());
    }
    Ok(())
}

pub(crate) fn rename(
    source: &CStr,
    destination: &CStr,
    flags: libc::c_uint,
) -> std::io::Result<()> {
    // SAFETY: both terminated paths remain live for the entire renameat2 call.
    if unsafe {
        libc::renameat2(
            libc::AT_FDCWD,
            source.as_ptr(),
            libc::AT_FDCWD,
            destination.as_ptr(),
            flags,
        )
    } != 0
    {
        return Err(std::io::Error::last_os_error());
    }
    Ok(())
}
