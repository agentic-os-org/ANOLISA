//! Authenticate the application-owned Unix endpoint before transmitting a callback.

use super::{read_callback, HookOutput, NativeExit, Result};
use std::{
    fs::{File, OpenOptions},
    io::{Read, Write},
    net::Shutdown,
    os::{
        fd::AsRawFd,
        unix::{
            fs::{FileTypeExt, MetadataExt, OpenOptionsExt},
            net::UnixStream,
        },
    },
    path::{Component, Path, PathBuf},
    time::{Duration, Instant},
};

// Pin each inode with O_PATH. Connecting through the socket descriptor also
// prevents a name replacement between metadata validation and connect.
fn connect(path: &Path, deadline: Instant) -> Result<UnixStream> {
    if !path.is_absolute() {
        return Err("expected absolute Codex worker socket".into());
    }
    let mut components = path.components().skip(1).peekable();
    let mut node = File::open("/")?;
    let uid = unsafe { libc::geteuid() };
    while let Some(component) = components.next() {
        let Component::Normal(name) = component else {
            return Err("invalid Codex worker socket path".into());
        };
        let last = components.peek().is_none();
        if last {
            let parent = node.metadata()?;
            if parent.uid() != uid || parent.mode() & 0o7777 != 0o700 {
                return Err("Codex worker socket requires a private directory".into());
            }
        }
        let entry = PathBuf::from(format!("/proc/self/fd/{}", node.as_raw_fd())).join(name);
        let flags = libc::O_PATH | libc::O_NOFOLLOW | if last { 0 } else { libc::O_DIRECTORY };
        node = OpenOptions::new()
            .read(true)
            .custom_flags(flags)
            .open(entry)?;
    }
    let metadata = node.metadata()?;
    if !metadata.file_type().is_socket()
        || metadata.uid() != uid
        || metadata.mode() & 0o7777 != 0o600
    {
        return Err("Codex worker requires a private owned socket".into());
    }
    let pinned = PathBuf::from(format!("/proc/self/fd/{}", node.as_raw_fd()));
    Ok(aw_service::connect_same_user(&pinned, deadline)?)
}

// The worker owns the mode-0600 socket in a private directory. Half-close
// delimits the bounded original payload; the leading reply byte is the exit code.
pub(super) fn callback(path: &str, event: &str) -> Result<HookOutput> {
    let deadline = Instant::now() + Duration::from_secs(58);
    let input = read_callback(matches!(event, "tool.before" | "tool.after"), deadline)?;
    let mut socket = connect(Path::new(path), deadline)?;
    socket.set_write_timeout(Some(deadline.saturating_duration_since(Instant::now())))?;
    let nonce = std::env::var("AW_CODEX_WORKER_NONCE")?;
    if nonce.len() != 64 || !nonce.bytes().all(|b| b.is_ascii_hexdigit()) {
        return Err("invalid Codex worker credential".into());
    }
    writeln!(socket, "{nonce}\n{event}")?;
    socket.write_all(&input)?;
    socket.shutdown(Shutdown::Write)?;
    socket.set_read_timeout(Some(deadline.saturating_duration_since(Instant::now())))?;
    let mut reply = Vec::new();
    socket.take(1024 * 1024 + 2).read_to_end(&mut reply)?;
    if reply.len() > 1024 * 1024 + 1 {
        return Err("Codex worker reply exceeds limit".into());
    }
    match reply.split_first() {
        Some((0, stdout)) if !stdout.is_empty() => Ok(HookOutput {
            exit: NativeExit::Code(0),
            stdout: stdout.to_vec(),
            stderr: Vec::new(),
        }),
        Some((2, stderr)) => Ok(HookOutput {
            exit: NativeExit::Code(2),
            stdout: Vec::new(),
            stderr: stderr.to_vec(),
        }),
        _ => Err("invalid Codex worker reply".into()),
    }
}

#[cfg(test)]
mod tests {
    use super::connect;
    use std::{
        fs::{self, Permissions},
        os::unix::{
            fs::{symlink, PermissionsExt},
            net::UnixListener,
        },
    };

    #[test]
    fn authenticates_private_socket_and_rejects_links_and_public_modes() {
        let temp = tempfile::tempdir().unwrap();
        let dir = temp.path().join("worker");
        fs::create_dir(&dir).unwrap();
        fs::set_permissions(&dir, Permissions::from_mode(0o700)).unwrap();
        let socket = dir.join("hooks.sock");
        let listener = UnixListener::bind(&socket).unwrap();
        fs::set_permissions(&socket, Permissions::from_mode(0o600)).unwrap();
        let connect = |path: &std::path::Path| {
            connect(path, super::Instant::now() + super::Duration::from_secs(1))
        };
        let _client = connect(&socket).unwrap();
        let _peer = listener.accept().unwrap();
        listener.set_nonblocking(true).unwrap();
        let alias = temp.path().join("alias");
        symlink(&dir, &alias).unwrap();
        assert!(connect(&alias.join("hooks.sock")).is_err());
        symlink(&socket, dir.join("link")).unwrap();
        assert!(connect(&dir.join("link")).is_err());
        fs::set_permissions(&socket, Permissions::from_mode(0o660)).unwrap();
        assert!(connect(&socket).is_err());
        fs::set_permissions(&socket, Permissions::from_mode(0o600)).unwrap();
        fs::set_permissions(&dir, Permissions::from_mode(0o750)).unwrap();
        assert!(connect(&socket).is_err());
        assert_eq!(
            listener.accept().unwrap_err().kind(),
            std::io::ErrorKind::WouldBlock
        );
    }
}
