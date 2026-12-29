//! Read bounded Status frames from a deployment-pinned AW management socket.

use super::{Reply, VERSION};
use crate::session_control::failure;
use crate::session_guard::{clock, kernel_error};
use agentsight_enforcement_protocol::RemoteError;
use socket2::{Domain, SockAddr, Socket, Type};
use std::fs::{self, File, OpenOptions};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::fs::{FileTypeExt, MetadataExt, OpenOptionsExt};
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Duration;

pub(super) struct Endpoint {
    socket: File,
    uid: u32,
    gid: u32,
}

impl Endpoint {
    pub(super) fn open(path: &Path, uid: u32) -> Result<Self, RemoteError> {
        let parent = path
            .parent()
            .filter(|_| path.is_absolute())
            .ok_or_else(|| failure("invalid_request", "absolute AW management socket required"))?;
        let dir = fs::symlink_metadata(parent).map_err(kernel_error)?;
        // SAFETY: geteuid has no preconditions.
        if !dir.is_dir() || dir.uid() != unsafe { libc::geteuid() } || dir.mode() & 0o022 != 0 {
            return Err(failure(
                "unauthorized",
                "AW socket requires a holder-controlled parent",
            ));
        }
        // Keep the original inode across path replacement and AW restart.
        let socket = OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_PATH | libc::O_NOFOLLOW)
            .open(path)
            .map_err(kernel_error)?;
        let meta = socket.metadata().map_err(kernel_error)?;
        if !meta.file_type().is_socket() || meta.uid() != uid || meta.mode() & 0o077 != 0 {
            return Err(failure(
                "unauthorized",
                "private AW management socket owned by runtime_uid required",
            ));
        }
        Ok(Self {
            socket,
            uid,
            gid: meta.gid(),
        })
    }

    fn connect(&self) -> io::Result<UnixStream> {
        let addr = SockAddr::unix(format!("/proc/self/fd/{}", self.socket.as_raw_fd()))?;
        let socket = Socket::new(Domain::UNIX, Type::STREAM, None)?;
        socket.set_nonblocking(true)?;
        // SAFETY: geteuid has no preconditions.
        if unsafe { libc::geteuid() } == self.uid {
            socket.connect(&addr)?;
        } else {
            connect_as(&socket, &addr, self.uid, self.gid)?;
        }
        let mut peer = std::mem::MaybeUninit::<libc::ucred>::uninit();
        let mut len = std::mem::size_of::<libc::ucred>() as libc::socklen_t;
        // SAFETY: getsockopt writes at most len bytes. Read only after full initialization.
        unsafe {
            if libc::getsockopt(
                socket.as_raw_fd(),
                libc::SOL_SOCKET,
                libc::SO_PEERCRED,
                peer.as_mut_ptr().cast(),
                &mut len,
            ) != 0
            {
                return Err(io::Error::last_os_error());
            }
            if len as usize != std::mem::size_of::<libc::ucred>()
                || peer.assume_init().uid != self.uid
            {
                return Err(io::Error::from(io::ErrorKind::PermissionDenied));
            }
        }
        socket.set_nonblocking(false)?;
        Ok(socket.into())
    }

    pub(super) fn status(&self) -> Result<Reply, RemoteError> {
        let deadline = clock(libc::CLOCK_MONOTONIC)? + 150_000_000;
        let remaining = || {
            deadline
                .checked_sub(clock(libc::CLOCK_MONOTONIC)?)
                .filter(|ns| *ns > 0)
                .map(Duration::from_nanos)
                .ok_or_else(|| failure("target_stale", "AW status deadline elapsed"))
        };
        let mut stream = self
            .connect()
            .map_err(|error| kernel_error(format!("connect AW management socket: {error}")))?;
        let request = serde_json::to_vec(&serde_json::json!({
            "api_version": VERSION, "identity": null, "deadline_ns":deadline,
            "operation":{"method":"status"}
        }))
        .map_err(kernel_error)?;
        let frame = [&(request.len() as u32).to_be_bytes()[..], &request].concat();
        stream
            .set_write_timeout(Some(remaining()?))
            .map_err(kernel_error)?;
        stream.write_all(&frame).map_err(kernel_error)?;
        let mut read = |mut dst: &mut [u8]| -> Result<(), RemoteError> {
            while !dst.is_empty() {
                stream
                    .set_read_timeout(Some(remaining()?))
                    .map_err(kernel_error)?;
                let count = stream.read(dst).map_err(|error| match error.kind() {
                    io::ErrorKind::WouldBlock | io::ErrorKind::TimedOut => {
                        failure("target_stale", "AW status deadline elapsed")
                    }
                    _ => kernel_error(format!("read AW status: {error}")),
                })?;
                if count == 0 {
                    return Err(failure("target_stale", "truncated AW status"));
                }
                dst = &mut dst[count..];
            }
            Ok(())
        };
        let mut length = [0; 4];
        read(&mut length)?;
        let size = u32::from_be_bytes(length) as usize;
        if !(1..=1_048_576).contains(&size) {
            return Err(failure("capacity_exceeded", "invalid AW status frame size"));
        }
        let mut body = vec![0; size];
        read(&mut body)?;
        remaining()?;
        serde_json::from_slice(&body)
            .map_err(|error| kernel_error(format!("invalid AW status: {error}")))
    }
}

// AW authenticates the effective UID at connect(2). Only the short-lived
// connector changes credentials. The holder owns the stream and all RPC IO.
fn connect_as(socket: &Socket, addr: &SockAddr, uid: u32, gid: u32) -> io::Result<()> {
    let fd = socket.as_raw_fd();
    let ptr = addr.as_ptr().cast();
    let len = addr.len();
    // SAFETY: the child uses only raw Linux syscalls on inherited descriptors
    // and stack data until _exit. No Rust destructors, locks or allocations.
    let child = unsafe { libc::fork() };
    if child < 0 {
        return Err(io::Error::last_os_error());
    }
    if child == 0 {
        // SAFETY: addr and socket remain valid in the forked address space.
        unsafe {
            let ok = libc::syscall(libc::SYS_setgroups, 0, std::ptr::null::<libc::gid_t>()) == 0
                && libc::syscall(libc::SYS_setgid, gid) == 0
                && libc::syscall(libc::SYS_setuid, uid) == 0
                && libc::connect(fd, ptr, len) == 0;
            libc::_exit(if ok { 0 } else { 1 });
        }
    }
    let mut status = 0;
    // SAFETY: wait only for this connector, with valid writable status storage.
    while unsafe { libc::waitpid(child, &mut status, 0) } < 0 {
        let err = io::Error::last_os_error();
        if err.kind() != io::ErrorKind::Interrupted {
            return Err(err);
        }
    }
    if status != 0 {
        return Err(io::Error::other("AW same-UID connect failed"));
    }
    Ok(())
}
