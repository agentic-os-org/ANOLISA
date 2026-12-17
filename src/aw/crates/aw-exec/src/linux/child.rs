//! Exclusive child ownership and bounded Linux process-group cleanup.

use super::{io_error, POLL_INTERVAL};
use crate::{CommandSpec, Error};
use std::{
    fs,
    io::{self, Read, Write},
    os::{
        fd::{AsRawFd, RawFd},
        unix::{net::UnixStream, process::CommandExt},
    },
    path::Path,
    process::{Child, ChildStderr, ChildStdin, ChildStdout, Command, ExitStatus, Stdio},
    thread,
    time::{Duration, Instant},
};

const MAX_SCAN_ENTRIES: usize = 65_536;

// Runs after fork with a private socket and uses only async-signal-safe syscalls.
fn admit_child(gate: RawFd) -> io::Result<()> {
    let pid = (unsafe { libc::getpid() } as u32).to_ne_bytes();
    let written = unsafe { libc::send(gate, pid.as_ptr().cast(), pid.len(), libc::MSG_NOSIGNAL) };
    if written != pid.len() as isize {
        return Err(io::Error::from_raw_os_error(libc::EPIPE));
    }
    let mut response: u8 = 0;
    let count = unsafe { libc::read(gate, (&mut response as *mut u8).cast(), 1) };
    if count != 1 || response != 1 {
        return Err(io::Error::from_raw_os_error(libc::EPERM));
    }
    Ok(())
}

pub(super) struct OwnedChild {
    child: Child,
    reaped: bool,
}

impl OwnedChild {
    pub(super) fn spawn(spec: &CommandSpec) -> Result<Self, Error> {
        Self::spawn_with_streams(spec, true, None)
    }

    pub(super) fn spawn_foreground(spec: &CommandSpec) -> Result<Self, Error> {
        Self::spawn_with_streams(spec, false, None)
    }

    pub(super) fn spawn_gated(
        spec: &CommandSpec,
        admit: impl FnOnce(u32) -> bool + Send,
    ) -> Result<Self, Error> {
        let (gate, child_gate) =
            UnixStream::pair().map_err(|error| io_error("launch gate", error))?;
        gate.set_read_timeout(Some(Duration::from_secs(5)))
            .map_err(|error| io_error("launch gate", error))?;
        child_gate
            .set_read_timeout(Some(Duration::from_secs(8)))
            .map_err(|error| io_error("launch gate", error))?;
        let peer_fd = gate.as_raw_fd();
        thread::scope(|scope| {
            let mut gate = &gate;
            let worker = thread::Builder::new()
                .name("aw-launch-admission".into())
                .spawn_scoped(scope, move || {
                    let mut bytes = [0; 4];
                    if gate.read_exact(&mut bytes).is_ok() && admit(u32::from_ne_bytes(bytes)) {
                        let _ = gate.write_all(&[1]);
                    }
                    let _ = gate.shutdown(std::net::Shutdown::Write);
                })
                .map_err(|error| io_error("launch gate", error))?;
            let result =
                Self::spawn_with_streams(spec, false, Some((child_gate.as_raw_fd(), peer_fd)));
            drop(child_gate);
            worker.join().map_err(|_| {
                io_error(
                    "launch gate",
                    io::Error::other("admission callback panicked"),
                )
            })?;
            result
        })
    }

    fn spawn_with_streams(
        spec: &CommandSpec,
        piped: bool,
        gate: Option<(RawFd, RawFd)>,
    ) -> Result<Self, Error> {
        let stream = || {
            if piped {
                Stdio::piped()
            } else {
                Stdio::inherit()
            }
        };
        let parent = std::process::id();
        let mut command = Command::new(&spec.program);
        // Nested Provider transports have separate process groups. Kill their
        // immediate command if the owning thread dies before cleanup can run.
        // SAFETY: the post-fork callback uses only async-signal-safe syscalls
        // and constructs an OS error; it takes no locks and does not allocate.
        unsafe {
            command.pre_exec(move || {
                if libc::prctl(libc::PR_SET_PDEATHSIG, libc::SIGKILL) < 0 {
                    return Err(io::Error::last_os_error());
                }
                // Close the race where the parent died before prctl.
                if libc::getppid() as u32 != parent {
                    libc::_exit(127);
                }
                if let Some((gate, peer)) = gate {
                    libc::close(peer);
                    admit_child(gate)?;
                }
                Ok(())
            });
        }
        let child = command
            .args(&spec.args)
            .current_dir(&spec.cwd)
            .env_clear()
            .envs(&spec.environment)
            .stdin(stream())
            .stdout(stream())
            .stderr(stream())
            .process_group(0)
            .spawn()
            .map_err(|e| io_error("spawn", e))?;
        Ok(Self {
            child,
            reaped: false,
        })
    }

    pub(super) fn id(&self) -> u32 {
        self.child.id()
    }

    pub(super) fn take_pipes(&mut self) -> Result<(ChildStdin, ChildStdout, ChildStderr), Error> {
        let missing = || io_error("pipe setup", io::Error::other("missing owned pipe"));
        Ok((
            self.child.stdin.take().ok_or_else(missing)?,
            self.child.stdout.take().ok_or_else(missing)?,
            self.child.stderr.take().ok_or_else(missing)?,
        ))
    }

    fn signal_group(&self) -> io::Result<()> {
        self.signal(libc::SIGKILL)
    }

    pub(super) fn signal(&self, signal: i32) -> io::Result<()> {
        // SAFETY: the unreaped group leader reserves the PGID until the final
        // group signal. Exclusive child reaping is required by the public API.
        if unsafe { libc::kill(-(self.id() as i32), signal) } < 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ESRCH) {
                return Err(error);
            }
        }
        Ok(())
    }

    pub(super) fn signal_leader(&self, signal: i32) -> io::Result<()> {
        // SAFETY: exclusive reaping keeps the worker PID reserved until cleanup.
        if unsafe { libc::kill(self.id() as i32, signal) } < 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ESRCH) {
                return Err(error);
            }
        }
        Ok(())
    }

    pub(super) fn observe_exit(&self) -> io::Result<bool> {
        // SAFETY: zero initializes siginfo_t; waitid fills this live allocation.
        // WNOWAIT observes termination without making the leader PID reusable.
        let mut info = unsafe { std::mem::zeroed::<libc::siginfo_t>() };
        let result = unsafe {
            libc::waitid(
                libc::P_PID,
                self.id(),
                &mut info,
                libc::WEXITED | libc::WNOHANG | libc::WNOWAIT,
            )
        };
        if result < 0 {
            let error = io::Error::last_os_error();
            if error.kind() == io::ErrorKind::Interrupted {
                return Ok(false);
            }
            return Err(error);
        }
        // SAFETY: successful waitid populated the child-event fields, or left PID zero.
        Ok(unsafe { info.si_pid() } != 0)
    }

    pub(super) fn terminate(&self) -> io::Result<()> {
        self.signal(libc::SIGTERM)?;
        let deadline = Instant::now() + crate::CHILD_TERMINATE_GRACE;
        while !self.observe_exit()? && Instant::now() < deadline {
            thread::sleep(POLL_INTERVAL.min(deadline.saturating_duration_since(Instant::now())));
        }
        Ok(())
    }

    pub(super) fn cleanup(&mut self) -> io::Result<ExitStatus> {
        let deadline = Instant::now() + crate::CHILD_CLEANUP_GRACE;
        self.signal_group()?;
        loop {
            if Instant::now() >= deadline {
                return Err(io::Error::new(
                    io::ErrorKind::TimedOut,
                    "cleanup deadline exceeded",
                ));
            }
            if self.observe_exit()? && group_stopped(self.id(), deadline)? {
                let status = self
                    .child
                    .try_wait()?
                    .ok_or_else(|| io::Error::other("exited child was not reapable"))?;
                self.reaped = true;
                return Ok(status);
            }
            thread::sleep(POLL_INTERVAL.min(deadline.saturating_duration_since(Instant::now())));
        }
    }
}

impl Drop for OwnedChild {
    fn drop(&mut self) {
        if !self.reaped {
            // Explicit cleanup reports errors; unwinding cannot block forever
            // on a kernel-stuck child. Only attempt a signal and nonblocking reap.
            let _ = self.signal_group();
            let _ = self.child.try_wait();
        }
    }
}

fn charge_scan(entries: &mut usize, deadline: Instant) -> io::Result<()> {
    *entries += 1;
    if *entries > MAX_SCAN_ENTRIES || Instant::now() >= deadline {
        return Err(io::Error::new(
            io::ErrorKind::TimedOut,
            "cleanup scan budget exceeded",
        ));
    }
    Ok(())
}

// A process can be reaped between listing, opening and reading its procfs entries.
fn pid_entry<T>(result: io::Result<T>) -> io::Result<Option<T>> {
    match result {
        Ok(entry) => Ok(Some(entry)),
        Err(error)
            if error.kind() == io::ErrorKind::NotFound
                || error.raw_os_error() == Some(libc::ESRCH) =>
        {
            Ok(None)
        }
        Err(error) => Err(error),
    }
}

fn group_state(path: &Path, group: u32) -> io::Result<Option<u8>> {
    let Some(stat) = pid_entry(fs::read(path))? else {
        return Ok(None);
    };
    parse_group_state(&stat, group)
}

fn parse_group_state(stat: &[u8], group: u32) -> io::Result<Option<u8>> {
    let invalid = || io::Error::new(io::ErrorKind::InvalidData, "invalid /proc task stat");
    // comm can contain arbitrary bytes and parentheses; only its suffix is ASCII.
    let end = stat
        .iter()
        .rposition(|byte| *byte == b')')
        .ok_or_else(invalid)?;
    let fields = std::str::from_utf8(&stat[end + 1..]).map_err(|_| invalid())?;
    let mut fields = fields.split_whitespace();
    let state = fields
        .next()
        .and_then(|s| s.as_bytes().first())
        .copied()
        .ok_or_else(invalid)?;
    // Retiring Linux tasks can report PGID -1 while losing their sighand.
    let pgid = fields
        .nth(1)
        .ok_or_else(invalid)?
        .parse::<libc::pid_t>()
        .map_err(|_| invalid())?;
    Ok((u32::try_from(pgid).ok() == Some(group)).then_some(state))
}

fn group_stopped(group: u32, deadline: Instant) -> io::Result<bool> {
    scan_group(fs::read_dir("/proc")?, group, deadline)
}

fn scan_group(
    processes: impl IntoIterator<Item = io::Result<fs::DirEntry>>,
    group: u32,
    deadline: Instant,
) -> io::Result<bool> {
    let mut scanned = 0;
    for entry in processes {
        charge_scan(&mut scanned, deadline)?;
        // A failed root read can end the scan before we see any group members.
        let entry = entry?;
        if entry.file_name().to_string_lossy().parse::<u32>().is_err() {
            continue;
        }
        match group_state(&entry.path().join("stat"), group)? {
            None => continue,
            Some(b'Z' | b'X') => {}
            Some(_) => return Ok(false),
        }
        // A zombie thread-group leader can still have running sibling threads.
        let Some(tasks) = pid_entry(fs::read_dir(entry.path().join("task")))? else {
            continue;
        };
        for task in tasks {
            let Some(task) = scan_task(task, &mut scanned, deadline)? else {
                continue;
            };
            if !matches!(
                group_state(&task.path().join("stat"), group)?,
                None | Some(b'Z' | b'X')
            ) {
                return Ok(false);
            }
        }
    }
    Ok(true)
}

fn scan_task(
    task: io::Result<fs::DirEntry>,
    scanned: &mut usize,
    deadline: Instant,
) -> io::Result<Option<fs::DirEntry>> {
    charge_scan(scanned, deadline)?;
    pid_entry(task)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn proc_root_read_errors_prevent_cleanup_verification() {
        let deadline = Instant::now() + crate::CHILD_CLEANUP_GRACE;
        for errno in [libc::ENOENT, libc::ESRCH, libc::EACCES] {
            let entries = [Err(io::Error::from_raw_os_error(errno))];
            let error = scan_group(entries, 123, deadline).unwrap_err();
            assert_eq!(error.raw_os_error(), Some(errno));
        }
    }

    #[test]
    fn task_directory_open_and_iteration_skip_reaped_tasks() -> io::Result<()> {
        let deadline = Instant::now() + crate::CHILD_CLEANUP_GRACE;
        let mut scanned = MAX_SCAN_ENTRIES - 2;
        for errno in [libc::ENOENT, libc::ESRCH] {
            let error = || io::Error::from_raw_os_error(errno);
            assert!(pid_entry::<fs::ReadDir>(Err(error()))?.is_none());
            assert!(scan_task(Err(error()), &mut scanned, deadline)?.is_none());
        }
        let task = Err(io::Error::from_raw_os_error(libc::ESRCH));
        let error = scan_task(task, &mut scanned, deadline).unwrap_err();
        assert_eq!(error.kind(), io::ErrorKind::TimedOut);
        Ok(())
    }

    #[test]
    fn task_directory_open_and_iteration_propagate_access_denial() {
        let deadline = Instant::now() + crate::CHILD_CLEANUP_GRACE;
        let mut scanned = 0;
        let denied = || io::Error::from_raw_os_error(libc::EACCES);
        assert_eq!(
            pid_entry::<fs::ReadDir>(Err(denied())).unwrap_err().kind(),
            io::ErrorKind::PermissionDenied
        );
        assert_eq!(
            scan_task(Err(denied()), &mut scanned, deadline)
                .unwrap_err()
                .kind(),
            io::ErrorKind::PermissionDenied
        );
    }

    #[test]
    fn proc_stat_accepts_retiring_tasks_and_non_utf8_names() {
        assert_eq!(
            parse_group_state(b"123 (retiring) R 0 -1 -1 0 -1", 321).unwrap(),
            None
        );
        assert_eq!(
            parse_group_state(b"123 (own\xff)ed) Z 1 321 321 0 -1", 321).unwrap(),
            Some(b'Z')
        );
        assert_eq!(
            parse_group_state(b"123 (other) R 1 456 456 0 -1", 321).unwrap(),
            None
        );
        assert!(parse_group_state(b"invalid", 321).is_err());
    }
}
