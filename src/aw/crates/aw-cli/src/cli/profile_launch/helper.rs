//! Use one startup deadline for the service helper's reply pipe and exit.

use super::{CleanupUnconfirmed, Result, SERVICE_READY, SERVICE_REJECTED};
use std::{
    io::{self, Read},
    os::fd::{AsRawFd, FromRawFd, OwnedFd},
    process::{Child, ExitStatus},
    time::{Duration, Instant},
};

fn remaining(deadline: Instant) -> io::Result<Duration> {
    deadline
        .checked_duration_since(Instant::now())
        .filter(|left| !left.is_zero())
        .ok_or_else(|| io::Error::new(io::ErrorKind::TimedOut, "service helper deadline exceeded"))
}

fn wait_readable(fd: &impl AsRawFd, deadline: Instant) -> io::Result<()> {
    let mut descriptor = libc::pollfd {
        fd: fd.as_raw_fd(),
        events: libc::POLLIN,
        revents: 0,
    };
    loop {
        let ms = remaining(deadline)?.as_millis().clamp(1, i32::MAX as u128) as i32;
        // SAFETY: the borrowed descriptor and pollfd outlive this poll.
        let ready = unsafe { libc::poll(&mut descriptor, 1, ms) };
        if ready > 0 {
            return Ok(());
        }
        if ready < 0 {
            let error = io::Error::last_os_error();
            if error.kind() != io::ErrorKind::Interrupted {
                return Err(error);
            }
        }
    }
}

fn read_reply(mut reader: io::PipeReader, deadline: Instant) -> io::Result<String> {
    let mut reply = Vec::new();
    let mut bytes = [0; 4096];
    loop {
        wait_readable(&reader, deadline)?;
        // This is the only reader. A readable pipe yields data or EOF.
        match reader.read(&mut bytes) {
            Ok(0) => return String::from_utf8(reply).map_err(io::Error::other),
            Ok(n) if reply.len() + n <= 64 * 1024 => reply.extend_from_slice(&bytes[..n]),
            Ok(_) => return Err(io::Error::other("service helper reply too large")),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(error) => return Err(error),
        }
    }
}

fn wait_exit(
    child: &mut Child,
    pidfd: Option<&OwnedFd>,
    deadline: Instant,
) -> io::Result<Option<ExitStatus>> {
    loop {
        match child.try_wait() {
            Err(error) if error.raw_os_error() == Some(libc::ECHILD) => return Ok(None),
            Ok(None) => {}
            result => return result,
        }
        if let Some(fd) = pidfd {
            wait_readable(fd, deadline)?;
        } else {
            // Only older kernels or restricted environments need polling.
            std::thread::sleep(remaining(deadline)?.min(Duration::from_millis(2)));
        }
    }
}

// Without a pidfd, only a waitable zombie can pin the numeric PID after exit.
fn retains_child() -> io::Result<bool> {
    let mut action = std::mem::MaybeUninit::uninit();
    // SAFETY: a null action only queries the current disposition.
    if unsafe { libc::sigaction(libc::SIGCHLD, std::ptr::null(), action.as_mut_ptr()) } != 0 {
        return Err(io::Error::last_os_error());
    }
    // SAFETY: sigaction filled the output on success.
    let action = unsafe { action.assume_init() };
    Ok(action.sa_sigaction == libc::SIG_DFL && action.sa_flags & libc::SA_NOCLDWAIT == 0)
}

fn stop(child: &mut Child, pidfd: Option<&OwnedFd>) -> io::Result<()> {
    match child.try_wait() {
        Ok(Some(_)) => return Ok(()),
        Err(error) if error.raw_os_error() == Some(libc::ECHILD) => return Ok(()),
        Err(error) => return Err(error),
        Ok(None) => {}
    }
    if let Some(fd) = pidfd {
        // SAFETY: signal only the pinned helper. A null siginfo requests default delivery.
        let null = std::ptr::null::<libc::siginfo_t>();
        let rc = unsafe {
            libc::syscall(
                libc::SYS_pidfd_send_signal,
                fd.as_raw_fd(),
                libc::SIGKILL,
                null,
                0,
            )
        };
        if rc < 0 {
            let error = io::Error::last_os_error();
            if error.raw_os_error() != Some(libc::ESRCH) && retains_child()? {
                child.kill()?;
            }
        }
    } else if retains_child()? {
        child.kill()?;
    }
    wait_exit(child, pidfd, Instant::now() + Duration::from_secs(1))?;
    Ok(())
}

pub(super) fn confirm(mut child: Child, reader: io::PipeReader, deadline: Instant) -> Result<()> {
    // SAFETY: pidfd_open accepts a PID and zero flags. A successful call returns
    // a fresh descriptor. Pin the helper even when the caller ignores SIGCHLD.
    let raw = unsafe { libc::syscall(libc::SYS_pidfd_open, child.id(), 0) };
    let pidfd = (raw >= 0).then(|| unsafe { OwnedFd::from_raw_fd(raw as i32) });
    let result = read_reply(reader, deadline).and_then(|reply| {
        wait_exit(&mut child, pidfd.as_ref(), deadline).map(|status| (reply, status))
    });
    let (reply, status) = match result {
        Ok(result) => result,
        Err(error) => {
            let detail = match stop(&mut child, pidfd.as_ref()) {
                Ok(()) => format!("{error}; service startup cleanup unconfirmed"),
                Err(cleanup) => format!("{error}; service helper cleanup unconfirmed: {cleanup}"),
            };
            return Err(CleanupUnconfirmed(detail).into());
        }
    };
    check_reply(&reply, status)
}

pub(super) fn check_reply(reply: &str, status: Option<ExitStatus>) -> Result<()> {
    // ECHILD is valid with auto-reaping. EOF alone says nothing about
    // whether the detached service is already running.
    if reply == SERVICE_READY && status.is_none_or(|s| s.success()) {
        return Ok(());
    }
    if let Some(reason) = reply
        .strip_prefix(SERVICE_REJECTED)
        .and_then(|s| s.strip_suffix('\n'))
    {
        if !reason.is_empty()
            && !reason.contains('\n')
            && status.is_none_or(|s| s.code() == Some(1))
        {
            return Err(reason.into());
        }
    }
    let failure = status.map_or_else(|| "auto-reaped".into(), |s| s.to_string());
    let detail = match reply.trim() {
        "" => "no reply",
        message => message,
    };
    Err(CleanupUnconfirmed(format!(
        "service helper {failure} ({detail}); service startup cleanup unconfirmed"
    ))
    .into())
}
