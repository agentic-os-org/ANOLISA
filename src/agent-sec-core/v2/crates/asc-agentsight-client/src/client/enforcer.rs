//! Shared bounded v5 enforcer socket exchange.

use socket2::{Domain, SockAddr, Socket, Type};
use std::io::{self, Read, Write};
use std::os::fd::OwnedFd;
use std::os::unix::net::UnixStream;
use std::path::Path;
use std::time::Instant;

pub(super) const PROTOCOL: u16 = 5;
pub(super) const MAX_FRAME: usize = 1024 * 1024;

#[cfg(target_os = "linux")]
fn peer_uid(stream: &UnixStream) -> io::Result<u32> {
    use nix::sys::socket::{getsockopt, sockopt::PeerCredentials};
    Ok(getsockopt(stream, PeerCredentials)?.uid())
}

#[cfg(not(target_os = "linux"))]
fn peer_uid(_stream: &UnixStream) -> io::Result<u32> {
    Err(io::Error::new(
        io::ErrorKind::Unsupported,
        "enforcer peer identity verification requires Linux",
    ))
}

pub(super) fn exchange(path: &Path, mut bytes: &[u8], deadline: Instant) -> io::Result<Vec<u8>> {
    let remaining = || {
        deadline
            .checked_duration_since(Instant::now())
            .filter(|d| !d.is_zero())
            .ok_or_else(|| io::Error::from(io::ErrorKind::TimedOut))
    };
    let socket = Socket::new(Domain::UNIX, Type::STREAM, None)?;
    socket.connect_timeout(&SockAddr::unix(path)?, remaining()?)?;
    socket.peer_addr()?;
    let mut stream = UnixStream::from(OwnedFd::from(socket));
    let uid = peer_uid(&stream)?;
    if uid != 0 && uid != nix::unistd::geteuid().as_raw() {
        return Err(io::ErrorKind::PermissionDenied.into());
    }
    while !bytes.is_empty() {
        stream.set_write_timeout(Some(remaining()?))?;
        let written = stream.write(bytes)?;
        if written == 0 {
            return Err(io::ErrorKind::WriteZero.into());
        }
        bytes = &bytes[written..];
    }
    let mut reply = Vec::new();
    let mut chunk = [0; 8192];
    loop {
        stream.set_read_timeout(Some(remaining()?))?;
        let n = stream.read(&mut chunk)?;
        if n == 0 {
            return Err(io::ErrorKind::UnexpectedEof.into());
        }
        let end = chunk[..n].iter().position(|&byte| byte == b'\n');
        let len = end.unwrap_or(n);
        if reply.len() + len > MAX_FRAME || end.is_some_and(|i| i + 1 != n) {
            return Err(io::ErrorKind::InvalidData.into());
        }
        reply.extend_from_slice(&chunk[..len]);
        if end.is_some() {
            return Ok(reply);
        }
    }
}
