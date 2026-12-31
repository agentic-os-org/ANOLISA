//! Bounded execution of environment probes.

use std::io::{self, Read};
use std::os::fd::AsRawFd;
use std::os::unix::process::CommandExt;
use std::process::{Child, Command, Output, Stdio};
use std::time::{Duration, Instant};

use nix::fcntl::{FcntlArg, OFlag, fcntl};
use nix::sys::signal::{Signal, killpg};
use nix::unistd::Pid;

const TIMEOUT: Duration = Duration::from_secs(3);
const POLL_INTERVAL: Duration = Duration::from_millis(2);
const OUTPUT_LIMIT: usize = 64 * 1024;

struct ProbeChild {
    child: Child,
    completed: bool,
}

impl Drop for ProbeChild {
    fn drop(&mut self) {
        if !self.completed {
            let _ = killpg(Pid::from_raw(self.child.id() as i32), Signal::SIGKILL);
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

pub(crate) fn run(program: &str, argument: &str) -> Option<Output> {
    let child = Command::new(program)
        .arg(argument)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .process_group(0)
        .spawn()
        .ok()?;
    let mut guard = ProbeChild {
        child,
        completed: false,
    };
    let mut stdout = guard.child.stdout.take();
    let mut stderr = guard.child.stderr.take();
    set_nonblocking(stdout.as_ref()?)?;
    set_nonblocking(stderr.as_ref()?)?;
    let mut stdout_bytes = Vec::new();
    let mut stderr_bytes = Vec::new();
    let deadline = Instant::now() + TIMEOUT;

    loop {
        if Instant::now() >= deadline {
            return None;
        }
        drain(&mut stdout, &mut stdout_bytes, deadline)?;
        drain(&mut stderr, &mut stderr_bytes, deadline)?;
        // Do not reap the group leader while descendants may hold its pipes:
        // keeping its PID reserved makes timeout cleanup safe from PID reuse.
        if stdout.is_none()
            && stderr.is_none()
            && let Some(status) = guard.child.try_wait().ok()?
        {
            guard.completed = true;
            return Some(Output {
                status,
                stdout: stdout_bytes,
                stderr: stderr_bytes,
            });
        }
        std::thread::sleep(POLL_INTERVAL);
    }
}

fn set_nonblocking(pipe: &impl AsRawFd) -> Option<()> {
    let fd = pipe.as_raw_fd();
    let flags = OFlag::from_bits_truncate(fcntl(fd, FcntlArg::F_GETFL).ok()?);
    fcntl(fd, FcntlArg::F_SETFL(flags | OFlag::O_NONBLOCK)).ok()?;
    Some(())
}

fn drain<T: Read>(pipe: &mut Option<T>, bytes: &mut Vec<u8>, deadline: Instant) -> Option<()> {
    let Some(reader) = pipe.as_mut() else {
        return Some(());
    };
    let mut buffer = [0; 4096];
    loop {
        if Instant::now() >= deadline {
            return None;
        }
        match reader.read(&mut buffer) {
            Ok(0) => {
                *pipe = None;
                return Some(());
            }
            Ok(count) => {
                if bytes.len() + count > OUTPUT_LIMIT {
                    return None;
                }
                bytes.extend_from_slice(&buffer[..count]);
            }
            Err(error) if error.kind() == io::ErrorKind::WouldBlock => return Some(()),
            Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
            Err(_) => return None,
        }
    }
}
