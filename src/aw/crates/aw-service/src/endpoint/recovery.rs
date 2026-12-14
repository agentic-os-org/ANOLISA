//! Ownership and liveness checks for restarting a private local service.

use super::{current_uid, permission};
use aw_exec::PackageLock;
use std::{
    fs::{self, File, Metadata, OpenOptions},
    io,
    os::{
        fd::AsRawFd,
        unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt},
    },
    path::Path,
    time::{Duration, Instant},
};

fn identity(meta: &Metadata) -> (u64, u64) {
    (meta.dev(), meta.ino())
}

fn private_lock(meta: &Metadata) -> bool {
    meta.is_file()
        && meta.uid() == current_uid()
        && meta.mode() & 0o7777 == 0o600
        && meta.nlink() == 1
}

fn existing_lock(path: &Path) -> io::Result<Option<File>> {
    let meta = match fs::symlink_metadata(path) {
        Ok(meta) => meta,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error),
    };
    if !private_lock(&meta) {
        return Err(permission("invalid service lock"));
    }
    let file = options().open(path)?;
    let opened = file.metadata()?;
    if !private_lock(&opened) || identity(&opened) != identity(&meta) {
        return Err(permission("service lock changed"));
    }
    Ok(Some(file))
}

fn options() -> OpenOptions {
    let mut options = OpenOptions::new();
    options
        .read(true)
        .write(true)
        .mode(0o600)
        .custom_flags(libc::O_NOFOLLOW | libc::O_CLOEXEC | libc::O_NONBLOCK);
    options
}

fn exclusive(file: File) -> io::Result<PackageLock> {
    // The guard owns this descriptor and releases the flock on drop.
    if unsafe { libc::flock(file.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) } != 0 {
        return Err(io::Error::last_os_error());
    }
    Ok(PackageLock::from_locked(file))
}

fn stale_endpoint(path: &Path, deadline: Instant) -> io::Result<Option<(u64, u64)>> {
    let meta = match fs::symlink_metadata(path) {
        Ok(meta) => meta,
        Err(error) if error.kind() == io::ErrorKind::NotFound => return Ok(None),
        Err(error) => return Err(error),
    };
    if !meta.file_type().is_socket() || meta.uid() != current_uid() || meta.mode() & 0o7777 != 0o600
    {
        return Err(permission("unsafe service socket"));
    }
    match crate::ipc::connect(path, deadline) {
        Err(error) if error.kind() == io::ErrorKind::ConnectionRefused => Ok(Some(identity(&meta))),
        Err(error) => Err(error),
        Ok(_) => Err(io::ErrorKind::AddrInUse.into()),
    }
}

pub(super) fn acquire_and_recover(state: &Path) -> io::Result<PackageLock> {
    let path = state.join("service.lock");
    let sockets = [
        state.join("aw.sock"),
        state.join(aw_config::service_paths::SEMANTIC_SOCKET),
    ];
    let Some(file) = existing_lock(&path)? else {
        // A failed first start must not mark pre-existing endpoints as ours.
        for socket in &sockets {
            match fs::symlink_metadata(socket) {
                Err(error) if error.kind() == io::ErrorKind::NotFound => {}
                Err(error) => return Err(error),
                Ok(_) => return Err(io::ErrorKind::AlreadyExists.into()),
            }
        }
        let file = options().create_new(true).open(path)?;
        if !private_lock(&file.metadata()?) {
            return Err(permission("invalid service lock"));
        }
        return exclusive(file);
    };
    let lock = exclusive(file)?;
    let deadline = Instant::now() + Duration::from_millis(50);
    let [control, semantic] = &sockets;
    let stale = [
        stale_endpoint(control, deadline)?,
        stale_endpoint(semantic, deadline)?,
    ];
    for (socket, old) in sockets.iter().zip(stale) {
        if let Some(old) = old {
            if identity(&fs::symlink_metadata(socket)?) != old {
                return Err(permission("service socket changed"));
            }
            fs::remove_file(socket)?;
        }
    }
    Ok(lock)
}

pub(crate) fn lock_existing(state: &Path) -> io::Result<Option<PackageLock>> {
    existing_lock(&state.join("service.lock"))?
        .map(exclusive)
        .transpose()
}

// Release the probe guard before spawning the child that takes the real lock.
pub(crate) fn restartable(state: &Path, socket: &Path, deadline: Instant) -> io::Result<bool> {
    let Some(_lock) = lock_existing(state)? else {
        return Ok(false);
    };
    Ok(stale_endpoint(socket, deadline)?.is_some())
}
