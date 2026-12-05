//! Verify that pre-opened non-stdio descriptors cannot survive exec.

use std::fs::File;
use std::io::{self, BufRead as _, BufReader, IoSlice, IoSliceMut, Read as _};
use std::mem::MaybeUninit;
use std::os::fd::{AsFd, AsRawFd as _, OwnedFd, RawFd};

use nix::sys::socket::{ControlMessage, MsgFlags, sendmsg};
use rustix::fs::{self, FileType, Mode, OFlags, ResolveFlags};
use rustix::net::{
    AddressFamily, RecvAncillaryBuffer, RecvAncillaryMessage, RecvFlags, SocketFlags, SocketType,
    recvmsg, socketpair,
};

use crate::{LandlockError, invalid};

pub(super) fn verify_close_on_exec() -> Result<(), LandlockError> {
    // The bulk operation can fall back to individual updates. Neither path
    // reports failure through close_fds, so verify the kernel's final state.
    close_fds::set_fds_cloexec(3, &[]);

    let fdinfo = proc_self_directory("self/fdinfo")?;
    for item in fs::Dir::read_from(&fdinfo)? {
        let item = item?;
        let name = item.file_name();
        if matches!(name.to_bytes(), b"." | b"..") {
            continue;
        }
        let fd = name
            .to_str()
            .ok()
            .and_then(|name| name.parse::<u32>().ok())
            .ok_or_else(|| invalid("invalid entry in /proc/self/fdinfo"))?;
        if fd < 3 {
            continue;
        }
        if fd_flags(&fdinfo, name)? & u64::from(OFlags::CLOEXEC.bits()) == 0 {
            return Err(invalid(format!("descriptor {fd} is missing close-on-exec")));
        }
    }
    Ok(())
}

/// Duplicate an inherited pipe's write end as a close-on-exec status channel.
/// Call in a single-threaded launcher before changing its descriptor table.
///
/// # Errors
/// Rejects invalid descriptors, non-pipe destinations, and aliases of stdio.
pub fn open_status_pipe(fd: u32) -> Result<File, LandlockError> {
    if fd < 3 {
        return Err(invalid("Landlock status FD must be at least 3"));
    }
    let fd = RawFd::try_from(fd).map_err(|_| invalid("Landlock status FD is out of range"))?;
    let pipe = duplicate_inherited_fd(fd)?;
    let stat = fs::fstat(&pipe)?;
    if FileType::from_raw_mode(stat.st_mode) != FileType::Fifo
        || fs::fcntl_getfl(&pipe)? & OFlags::ACCMODE != OFlags::WRONLY
    {
        return Err(invalid("Landlock status FD must be a pipe's write end"));
    }
    for stdio in [
        io::stdin().as_fd(),
        io::stdout().as_fd(),
        io::stderr().as_fd(),
    ] {
        if let Ok(other) = fs::fstat(stdio)
            && (other.st_dev, other.st_ino) == (stat.st_dev, stat.st_ino)
        {
            return Err(invalid("Landlock status FD must not alias standard I/O"));
        }
    }
    Ok(File::from(pipe))
}

fn duplicate_inherited_fd(fd: RawFd) -> Result<OwnedFd, LandlockError> {
    // SCM_RIGHTS turns a numeric FD into an owned duplicate without an unsafe
    // borrow or an inode permission check. It preserves the supervisor's open
    // file description, including status flags such as O_NONBLOCK.
    let (send, receive) = socketpair(
        AddressFamily::UNIX,
        SocketType::DGRAM,
        SocketFlags::CLOEXEC,
        None,
    )?;
    sendmsg::<()>(
        send.as_raw_fd(),
        &[IoSlice::new(&[0])],
        &[ControlMessage::ScmRights(&[fd])],
        MsgFlags::empty(),
        None,
    )
    .map_err(io::Error::from)?;
    let mut space = [MaybeUninit::uninit(); rustix::cmsg_space!(ScmRights(1))];
    let mut control = RecvAncillaryBuffer::new(&mut space);
    recvmsg(
        &receive,
        &mut [IoSliceMut::new(&mut [0])],
        &mut control,
        RecvFlags::CMSG_CLOEXEC,
    )?;
    for message in control.drain() {
        if let RecvAncillaryMessage::ScmRights(mut fds) = message
            && let Some(fd) = fds.next()
        {
            return Ok(fd);
        }
    }
    Err(invalid("cannot duplicate the inherited Landlock status FD"))
}

const PROC_RESOLVE: ResolveFlags = ResolveFlags::BENEATH
    .union(ResolveFlags::NO_XDEV)
    .union(ResolveFlags::NO_MAGICLINKS);

fn proc_self_directory(path: &str) -> Result<OwnedFd, LandlockError> {
    let directory_flags = OFlags::RDONLY | OFlags::DIRECTORY | OFlags::CLOEXEC;
    let procfs = fs::open("/proc", directory_flags | OFlags::NOFOLLOW, Mode::empty())?;
    if fs::fstatfs(&procfs)?.f_type != fs::PROC_SUPER_MAGIC {
        return Err(invalid(
            "/proc does not provide kernel descriptor information",
        ));
    }

    // Resolve self inside the verified procfs mount. Nested mount points can
    // otherwise supply an untrustworthy view of the descriptor table.
    Ok(fs::openat2(
        &procfs,
        path,
        directory_flags,
        Mode::empty(),
        PROC_RESOLVE,
    )?)
}

fn fd_flags(directory: &OwnedFd, name: impl rustix::path::Arg) -> Result<u64, LandlockError> {
    let info = fs::openat2(
        directory,
        name,
        OFlags::RDONLY | OFlags::CLOEXEC,
        Mode::empty(),
        PROC_RESOLVE | ResolveFlags::NO_SYMLINKS,
    )?;
    descriptor_flags(File::from(info))
}

fn descriptor_flags(file: File) -> Result<u64, LandlockError> {
    // Current fdinfo flags include O_CLOEXEC when FD_CLOEXEC is set.
    // The flags line precedes type-specific data and fits within this bound.
    for line in BufReader::new(file).take(512).lines() {
        let line = line?;
        if let Some(value) = line.strip_prefix("flags:") {
            return u64::from_str_radix(value.trim(), 8)
                .map_err(|_| invalid("invalid flags in /proc/self/fdinfo"));
        }
    }
    Err(invalid("missing flags in /proc/self/fdinfo"))
}
