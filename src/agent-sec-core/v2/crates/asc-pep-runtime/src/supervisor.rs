//! Supervises the helper process group and verifies its installation handshake.

use crate::PepError;
use asc_sandbox_types::{ExecutionResult, ExecutionSpec, LinuxSandboxOptions};
use std::path::Path;

/// Waits for the isolated process tree without changing host signal handlers.
///
/// # Errors
/// Returns errors before spawn or for malformed helper output.
pub fn run(helper: &Path, spec: &ExecutionSpec) -> Result<ExecutionResult, PepError> {
    run_with_options(helper, spec, LinuxSandboxOptions::default(), false)
}

#[cfg(target_os = "linux")]
pub(crate) fn run_with_options(
    helper: &Path,
    spec: &ExecutionSpec,
    options: LinuxSandboxOptions,
    bridge_socket_stdio: bool,
) -> Result<ExecutionResult, PepError> {
    linux::run(helper, spec, options, false, bridge_socket_stdio)
}

#[cfg(target_os = "linux")]
pub(crate) fn preflight_landlock(
    helper: &Path,
    spec: &ExecutionSpec,
    options: LinuxSandboxOptions,
) -> Result<(), PepError> {
    let result = linux::run(helper, spec, options, true, false)?;
    if let Some(error) = result.error {
        return Err(PepError::Unsupported(format!(
            "Landlock required preflight failed: {error}"
        )));
    }
    Ok(())
}

/// Linux namespace enforcement is unavailable on other operating systems.
///
/// # Errors
/// Always returns unsupported; never executes without isolation.
#[cfg(not(target_os = "linux"))]
pub(crate) fn run_with_options(
    _helper: &Path,
    _spec: &ExecutionSpec,
    _options: LinuxSandboxOptions,
    _bridge_socket_stdio: bool,
) -> Result<ExecutionResult, PepError> {
    Err(PepError::Unsupported("linux-sandbox requires Linux".into()))
}

#[cfg(target_os = "linux")]
mod linux {
    use super::{ExecutionResult, ExecutionSpec, LinuxSandboxOptions, Path, PepError};
    use asc_sandbox_types::BackendStatus;
    use rustix::fs::{FileType, MemfdFlags, SealFlags, fstat};
    use rustix::net::{SocketAddrAny, SocketAddrUnix, getpeername, getsockname};
    use rustix::process::{Pid, Signal, kill_process, kill_process_group};
    use std::fs::File;
    use std::io::{BufRead as _, BufReader, IsTerminal as _, Read as _, Seek as _, Write as _};
    use std::os::fd::{AsFd, AsRawFd as _};
    use std::os::unix::process::{CommandExt as _, ExitStatusExt as _};
    use std::process::{Child, Command, ExitStatus, Stdio};
    use std::sync::mpsc;
    use std::time::{Duration, Instant};

    fn io(error: rustix::io::Errno) -> std::io::Error {
        error.into()
    }

    #[derive(Default)]
    struct Handshake {
        landlock: asc_sandbox_types::LandlockMode,
        result: ExecutionResult,
        exited: bool,
    }
    impl Handshake {
        fn accept(&mut self, message: Result<BackendStatus, String>) {
            match message {
                Ok(BackendStatus::Installed)
                    if self.landlock.is_off() && !self.result.installed && !self.exited =>
                {
                    self.result.installed = true;
                }
                Ok(BackendStatus::InstalledWithLandlock { landlock })
                    if !self.result.installed
                        && !self.exited
                        && landlock.satisfies(self.landlock) =>
                {
                    self.result.installed = true;
                    self.result.evidence =
                        asc_sandbox_types::BackendEvidence::LinuxSandbox { landlock };
                }
                Ok(BackendStatus::Started)
                    if self.result.installed && !self.result.started && !self.exited =>
                {
                    self.result.started = true;
                }
                Ok(BackendStatus::Exited { exit_code, signal })
                    if self.result.started
                        && !self.exited
                        && (exit_code.is_some() ^ signal.is_some()) =>
                {
                    self.result.exit_code = exit_code;
                    self.result.signal = signal;
                    self.exited = true;
                }
                Ok(BackendStatus::Failed { message }) => self.result.error = Some(message),
                _ => self.result.error = Some("invalid backend handshake order or data".into()),
            }
        }
    }

    fn sealed_spec(spec: &ExecutionSpec, options: LinuxSandboxOptions) -> Result<File, PepError> {
        let fd = rustix::fs::memfd_create(
            "asc-execution",
            MemfdFlags::ALLOW_SEALING | MemfdFlags::CLOEXEC,
        )
        .map_err(io)?;
        let mut input = File::from(fd);
        input.write_all(&serde_json::to_vec(
            &asc_sandbox_types::LinuxExecutionSpec {
                spec,
                landlock: options.landlock,
            },
        )?)?;
        input.rewind()?;
        rustix::fs::fcntl_add_seals(
            &input,
            SealFlags::WRITE | SealFlags::GROW | SealFlags::SHRINK | SealFlags::SEAL,
        )
        .map_err(io)?;
        Ok(input)
    }

    pub(super) fn run(
        helper: &Path,
        spec: &ExecutionSpec,
        options: LinuxSandboxOptions,
        preflight: bool,
        bridge_socket_stdio: bool,
    ) -> Result<ExecutionResult, PepError> {
        let input = sealed_spec(spec, options)?;
        let (read_fd, write_fd) =
            rustix::pipe::pipe_with(rustix::pipe::PipeFlags::CLOEXEC).map_err(io)?;
        // A foreground terminal must stay usable by interactive agents. We never
        // move the embedding process's terminal or signal its whole process group.
        let terminal = std::io::stdin().is_terminal()
            || std::io::stdout().is_terminal()
            || std::io::stderr().is_terminal();
        let mut command = Command::new(helper);
        if preflight {
            command.arg("--preflight-landlock");
        }
        command
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .arg("--execution-spec-fd")
            .arg(input.as_raw_fd().to_string())
            .arg("--status-fd")
            .arg(write_fd.as_raw_fd().to_string());
        if bridge_socket_stdio {
            if is_socket_pair(std::io::stdin())? {
                command.stdin(Stdio::null());
            }
            if is_socket_pair(std::io::stdout())? {
                command.stdout(Stdio::piped());
            }
            if is_socket_pair(std::io::stderr())? {
                command.stderr(Stdio::piped());
            }
        }
        if !terminal {
            command.process_group(0);
        }
        let mut child = linux_sandbox::runtime::spawn_with_fds(
            &mut command,
            &[input.as_raw_fd(), write_fd.as_raw_fd()],
        )?;
        drop(input);
        drop(write_fd);
        let stdout = child
            .stdout
            .take()
            .map(|pipe| forward(pipe, std::io::stdout()));
        let stderr = child
            .stderr
            .take()
            .map(|pipe| forward(pipe, std::io::stderr()));
        let pid = i32::try_from(child.id())
            .ok()
            .and_then(Pid::from_raw)
            .ok_or_else(|| PepError::Protocol("invalid helper PID".into()))?;
        let (sender, receiver) = mpsc::channel();
        let reader = std::thread::spawn(move || read_status(File::from(read_fd), &sender));
        let mut handshake = Handshake {
            landlock: options.landlock,
            ..Handshake::default()
        };
        let outcome = wait(&mut child, pid, terminal, &receiver, &mut handshake);
        if outcome.is_err() {
            terminate(pid, terminal);
            let _ = child.wait();
        }
        // The helper-only write descriptor closes when its PID namespace is torn down.
        let _ = reader.join();
        for message in receiver.try_iter() {
            handshake.accept(message);
        }
        for output in [stdout, stderr].into_iter().flatten() {
            if let Err(error) = output
                .join()
                .unwrap_or_else(|_| Err(std::io::Error::other("sandbox output relay stopped")))
            {
                handshake
                    .result
                    .error
                    .get_or_insert_with(|| format!("sandbox output relay failed: {error}"));
            }
        }
        let monitor = outcome?;
        if preflight {
            if handshake.result.error.is_none()
                && !(monitor.success() && handshake.result.installed && !handshake.result.started)
            {
                handshake.result.error =
                    Some("missing successful installation-only handshake".into());
            }
        } else if handshake.result.error.is_none() {
            if let Some(signal) = monitor.signal() {
                handshake.result.cancel_signal.get_or_insert(signal);
            }
            if !handshake.exited && handshake.result.cancel_signal.is_none() {
                handshake.result.error = Some(
                    "backend exited without a complete installation/execution handshake".into(),
                );
            }
        }
        Ok(handshake.result)
    }

    fn is_socket_pair(fd: impl AsFd) -> std::io::Result<bool> {
        let fd = fd.as_fd();
        match fstat(fd) {
            Ok(stat) if FileType::from_raw_mode(stat.st_mode) == FileType::Socket => {}
            Ok(_) | Err(rustix::io::Errno::BADF) => return Ok(false),
            Err(error) => return Err(io(error)),
        }
        // Compare the kernel address directly. Converting an unnamed address to
        // SocketAddrUnix can normalize it to an empty pathname in rustix.
        let unnamed = SocketAddrAny::from(SocketAddrUnix::new_unnamed());
        if getsockname(fd).map_err(io)? == unnamed
            && getpeername(fd).map_err(io)?.as_ref() == Some(&unnamed)
        {
            Ok(true)
        } else {
            Err(std::io::Error::other(
                "sandbox stdio socket is not an anonymous Unix socket pair",
            ))
        }
    }

    #[cfg(test)]
    #[test]
    fn stdio_bridge_accepts_socket_pairs_and_preserves_ordinary_pipes() {
        let (socket, _peer) = std::os::unix::net::UnixStream::pair().unwrap();
        let (pipe, _writer) = rustix::pipe::pipe().unwrap();
        let network = rustix::net::socket(
            rustix::net::AddressFamily::INET,
            rustix::net::SocketType::STREAM,
            None,
        )
        .unwrap();
        assert!(is_socket_pair(socket).unwrap());
        assert!(!is_socket_pair(pipe).unwrap());
        assert!(is_socket_pair(network).is_err());
    }

    fn forward(
        mut input: impl std::io::Read + Send + 'static,
        mut output: impl std::io::Write + Send + 'static,
    ) -> std::thread::JoinHandle<std::io::Result<()>> {
        std::thread::spawn(move || {
            let mut buffer = [0; 8192];
            loop {
                let bytes = match input.read(&mut buffer) {
                    Err(error) if error.kind() == std::io::ErrorKind::Interrupted => continue,
                    result => result?,
                };
                if bytes == 0 {
                    return Ok(());
                }
                output.write_all(&buffer[..bytes])?;
                output.flush()?;
            }
        })
    }

    fn read_status(file: File, sender: &mpsc::Sender<Result<BackendStatus, String>>) {
        let mut source = BufReader::new(file);
        loop {
            let mut line = String::new();
            let message = match (&mut source).take(16_385).read_line(&mut line) {
                Ok(0) => break,
                Ok(_) if line.len() <= 16_384 && line.ends_with('\n') => {
                    serde_json::from_str(&line).map_err(|error| error.to_string())
                }
                Ok(_) => Err("oversized or incomplete backend status".into()),
                Err(error) => Err(error.to_string()),
            };
            let malformed = message.is_err();
            if sender.send(message).is_err() || malformed {
                break;
            }
        }
    }

    fn terminate(pid: Pid, terminal: bool) {
        // Killing bubblewrap also tears down its PID namespace, including
        // descendants that changed their session or process group.
        if terminal {
            let _ = kill_process(pid, Signal::KILL);
        } else {
            let _ = kill_process_group(pid, Signal::KILL);
        }
    }

    fn wait(
        child: &mut Child,
        pid: Pid,
        terminal: bool,
        receiver: &mpsc::Receiver<Result<BackendStatus, String>>,
        handshake: &mut Handshake,
    ) -> Result<ExitStatus, std::io::Error> {
        let start = Instant::now();
        loop {
            for message in receiver.try_iter() {
                handshake.accept(message);
            }
            if !handshake.result.installed && start.elapsed() > Duration::from_secs(30) {
                handshake.result.error = Some("sandbox installation timed out".into());
            }
            if handshake.result.error.is_some() {
                terminate(pid, terminal);
            }
            if let Some(status) = child.try_wait()? {
                return Ok(status);
            }
            std::thread::sleep(Duration::from_millis(10));
        }
    }
}
