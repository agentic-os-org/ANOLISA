use std::fs::{self, File};
use std::io::{self, Read, Write};
use std::os::fd::AsRawFd;
use std::os::unix::{
    fs::{OpenOptionsExt, PermissionsExt},
    process::CommandExt,
};
use std::path::Path;
use std::process::{Child, Command, Stdio};
use std::time::{Duration, Instant};

use nix::libc;
use wait_timeout::ChildExt;

use super::raw_cli::{raw_cli_shared_run_guard, RawCliRunGuard};
use super::terminal_recording::TerminalRecording;

const ROWS: u16 = 24;
const DEADLINE: Duration = Duration::from_secs(5);
const QUIET: Duration = Duration::from_millis(50);

pub(crate) struct TerminalSession {
    child: Child,
    master: File,
    terminal: File,
    original_termios: libc::termios,
    original_flags: i32,
    parser: vt100::Parser,
    raw: Vec<u8>,
    action_start: usize,
    last_output: Instant,
    root: tempfile::TempDir,
    recording: Option<TerminalRecording>,
    _gate: RawCliRunGuard,
}

impl TerminalSession {
    pub(crate) fn spawn(integration: &str, cols: u16) -> Self {
        Self::spawn_for_shell("bash", integration, cols)
    }

    pub(crate) fn spawn_for_shell(shell: &str, integration: &str, cols: u16) -> Self {
        Self::spawn_with_startup(shell, integration, cols, &[])
    }

    pub(crate) fn spawn_with_startup(
        shell: &str,
        integration: &str,
        cols: u16,
        files: &[(&str, &str)],
    ) -> Self {
        Self::spawn_with_startup_env(shell, integration, cols, files, &[])
    }

    pub(crate) fn spawn_for_shell_with_env(
        shell: &str,
        integration: &str,
        cols: u16,
        extra_envs: &[(&str, &str)],
    ) -> Self {
        Self::spawn_with_startup_env(shell, integration, cols, &[], extra_envs)
    }

    pub(crate) fn spawn_for_shell_with_startup_env(
        shell: &str,
        integration: &str,
        cols: u16,
        files: &[(&str, &str)],
        extra_envs: &[(&str, &str)],
    ) -> Self {
        Self::spawn_with_startup_env(shell, integration, cols, files, extra_envs)
    }

    fn spawn_with_startup_env(
        shell: &str,
        integration: &str,
        cols: u16,
        files: &[(&str, &str)],
        extra_envs: &[(&str, &str)],
    ) -> Self {
        Self::spawn_with_recording(shell, integration, cols, files, extra_envs, None)
    }

    pub(crate) fn spawn_for_shell_with_recording(
        shell: &str,
        integration: &str,
        cols: u16,
        files: &[(&str, &str)],
        extra_envs: &[(&str, &str)],
        recording_name: &str,
    ) -> Self {
        Self::spawn_with_recording(
            shell,
            integration,
            cols,
            files,
            extra_envs,
            Some(recording_name),
        )
    }

    fn spawn_with_recording(
        shell: &str,
        integration: &str,
        cols: u16,
        files: &[(&str, &str)],
        extra_envs: &[(&str, &str)],
        recording_name: Option<&str>,
    ) -> Self {
        let gate = raw_cli_shared_run_guard();
        let temp_base = std::env::temp_dir()
            .canonicalize()
            .expect("canonical screen fixture temp directory");
        let root = tempfile::Builder::new()
            .prefix("cosh-screen-")
            .tempdir_in(temp_base)
            .expect("screen fixture HOME");
        fs::write(root.path().join(".bashrc"), "PS1='screen$ '\n").unwrap();
        fs::write(
            root.path().join(".zshrc"),
            "PROMPT='screen$ '\nRPROMPT=''\nbindkey -e\n",
        )
        .unwrap();
        fs::write(
            root.path().join("inputrc"),
            "set editing-mode emacs\nset enable-bracketed-paste on\n",
        )
        .unwrap();
        fs::create_dir(root.path().join(".copilot-shell")).unwrap();
        fs::write(
            root.path().join(".copilot-shell/config.toml"),
            "[shell]\nadapter_default = 'fake'\n",
        )
        .unwrap();
        for (name, contents) in files {
            let path = root.path().join(name);
            if let Some(parent) = path.parent() {
                fs::create_dir_all(parent).expect("create startup fixture directory");
            }
            fs::write(&path, contents).expect("write startup fixture");
            if name.starts_with("bin/") {
                fs::set_permissions(&path, fs::Permissions::from_mode(0o755))
                    .expect("make startup fixture executable");
            }
        }
        let expanded_envs: Vec<(&str, String)> = extra_envs
            .iter()
            .map(|(key, value)| {
                (
                    *key,
                    value.replace("$HOME", &root.path().display().to_string()),
                )
            })
            .collect();
        let size = libc::winsize {
            ws_row: ROWS,
            ws_col: cols,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        let pty = nix::pty::openpty(Some(&size), None).expect("screen PTY");
        let master = File::from(pty.master);
        let slave = File::from(pty.slave);
        let original_termios = read_termios(&slave);
        let original_flags = unsafe { libc::fcntl(slave.as_raw_fd(), libc::F_GETFL) };
        assert!(original_flags >= 0, "read parent terminal flags");
        let flags = unsafe { libc::fcntl(master.as_raw_fd(), libc::F_GETFL) };
        assert!(flags >= 0);
        assert_eq!(
            unsafe { libc::fcntl(master.as_raw_fd(), libc::F_SETFL, flags | libc::O_NONBLOCK) },
            0
        );
        let mut command = Command::new(env!("CARGO_BIN_EXE_cosh-shell"));
        command
            .arg0("cosh")
            .args(["--shell", shell])
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .env("HOME", root.path())
            .env("TMPDIR", root.path())
            .env("INPUTRC", root.path().join("inputrc"))
            .env("HISTFILE", "/dev/null")
            .env("TERM", "xterm-256color")
            .env("LANG", "C.UTF-8")
            .env("LC_ALL", "C.UTF-8")
            .env("COSH_SHELL_INTEGRATION", integration)
            .env("COSH_SHELL_BOOTSTRAP_PATH", "0")
            .env("COSH_SHELL_STARTUP_BANNER", "0")
            .env("COSH_SHELL_HEALTH_SCAN", "disabled")
            .env("COSH_RECOMMENDATIONS_ENABLED", "0")
            .envs(expanded_envs.iter().map(|(key, value)| (*key, value)))
            .current_dir(root.path())
            .stdin(Stdio::from(slave.try_clone().unwrap()))
            .stdout(Stdio::from(slave.try_clone().unwrap()))
            .stderr(Stdio::from(slave.try_clone().unwrap()));
        unsafe {
            command.pre_exec(|| {
                if libc::setsid() < 0
                    || libc::ioctl(libc::STDIN_FILENO, libc::TIOCSCTTY as _, 0) < 0
                {
                    return Err(io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let recording = recording_name.map(|name| {
            let language = extra_envs
                .iter()
                .find_map(|(key, value)| (*key == "COSH_SHELL_LANG").then_some(*value))
                .unwrap_or("en");
            let mut recording = TerminalRecording::new(name, shell, language, ROWS, cols);
            let adapter = expanded_envs
                .iter()
                .find_map(|(key, value)| (*key == "COSH_SHELL_ADAPTER").then_some(value.as_str()))
                .unwrap_or("fake");
            let provider = expanded_envs
                .iter()
                .find_map(|(key, value)| (*key == "COSH_CORE_PATH").then_some(value.as_str()));
            recording.provider_fixture(adapter, provider);
            recording
        });
        let child = command.spawn().expect("spawn screen session");
        let mut session = Self {
            child,
            master,
            terminal: slave,
            original_termios,
            original_flags,
            parser: vt100::Parser::new(ROWS, cols, 0),
            raw: Vec::new(),
            action_start: 0,
            last_output: Instant::now(),
            root,
            recording,
            _gate: gate,
        };
        if let Some(recording) = &mut session.recording {
            recording.bind_process(session.child.id());
        }
        let mut expected = vt100::Parser::new(ROWS, cols, 0);
        expected.process(session.published_prompt().as_bytes());
        session.wait_screen("initial prompt", |screen| {
            screen
                .contents()
                .trim_end()
                .ends_with(expected.screen().contents().trim_end())
        });
        session
    }

    pub(crate) fn home(&self) -> &Path {
        self.root.path()
    }

    pub(crate) fn prompt(&self) -> String {
        "screen$ ".into()
    }

    pub(crate) fn published_prompt(&self) -> String {
        "screen$ ".into()
    }

    pub(crate) fn screen(&self) -> &vt100::Screen {
        self.parser.screen()
    }

    /// Every byte read so far, including rows already scrolled off the screen.
    pub(crate) fn raw_output(&self) -> String {
        String::from_utf8_lossy(&self.raw).into_owned()
    }

    pub(crate) fn send(&mut self, bytes: &[u8]) {
        self.action_start = self.raw.len();
        let deadline = Instant::now() + DEADLINE;
        let mut written = 0;
        while written < bytes.len() {
            assert!(Instant::now() < deadline, "PTY write timeout");
            match self.master.write(&bytes[written..]) {
                Ok(0) => panic!("PTY write closed"),
                Ok(count) => {
                    if let Some(recording) = &mut self.recording {
                        recording.bytes("input", &bytes[written..written + count]);
                    }
                    written += count;
                }
                Err(error) if error.kind() == io::ErrorKind::WouldBlock => self.read_output(),
                Err(error) => panic!("PTY write: {error}"),
            }
        }
    }

    /// Sends a line so that cosh finds the shell's whole answer waiting, as on
    /// a busy host: the shell answers while cosh is stopped. Each step waits
    /// for evidence, so a slow host fails here instead of skipping the case.
    pub(crate) fn send_with_batched_answer(&mut self, bytes: &[u8]) {
        let cosh = self.child.id() as i32;
        let children = fs::read_to_string(format!("/proc/{cosh}/task/{cosh}/children"))
            .expect("list cosh children");
        let shell: i32 = children.trim().parse().expect("one shell child");
        let shell_terminal = fs::OpenOptions::new()
            .read(true)
            .custom_flags(libc::O_NOCTTY | libc::O_NONBLOCK)
            .open(format!("/proc/{shell}/fd/0"))
            .expect("open shell terminal");
        let queued = || {
            let mut count: libc::c_int = 0;
            let result =
                unsafe { libc::ioctl(shell_terminal.as_raw_fd(), libc::FIONREAD as _, &mut count) };
            assert_eq!(result, 0, "read shell input queue");
            count
        };

        signal(shell, libc::SIGSTOP);
        wait_steady("shell stops", || all_threads_stopped(shell));
        assert_eq!(queued(), 0, "shell input before the line");
        self.send(bytes);
        wait_steady("cosh forwards the line", || queued() > 0);
        signal(cosh, libc::SIGSTOP);
        // A sent signal has not stopped anything yet, and each thread stops on
        // its own. The shell may answer only once none of them can read.
        wait_steady("cosh stops", || all_threads_stopped(cosh));
        signal(shell, libc::SIGCONT);
        // Readline leaves canonical mode only while it waits at a prompt.
        wait_steady("shell returns to its prompt", || {
            queued() == 0
                && read_termios(&shell_terminal).c_lflag & libc::ICANON == 0
                && process_state(shell) == 'S'
        });
        assert!(
            all_threads_stopped(cosh),
            "cosh ran while the shell answered"
        );
        signal(cosh, libc::SIGCONT);
    }

    pub(crate) fn resize(&mut self, cols: u16) {
        self.resize_to(ROWS, cols);
    }

    pub(crate) fn resize_to(&mut self, rows: u16, cols: u16) {
        self.action_start = self.raw.len();
        // Keep the same parser, changing its geometry before consuming the
        // shell's response to SIGWINCH. Old output is never replayed at a new size.
        self.parser.screen_mut().set_size(rows, cols);
        let size = libc::winsize {
            ws_row: rows,
            ws_col: cols,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        assert_eq!(
            unsafe { libc::ioctl(self.master.as_raw_fd(), libc::TIOCSWINSZ as _, &size) },
            0,
            "resize parent PTY"
        );
        if let Some(recording) = &mut self.recording {
            recording.resize(rows, cols);
        }
    }

    pub(crate) fn wait_screen(&mut self, label: &str, predicate: impl Fn(&vt100::Screen) -> bool) {
        let deadline = Instant::now() + DEADLINE;
        loop {
            self.read_output();
            if self.raw.len() > self.action_start
                && self.last_output.elapsed() >= QUIET
                && predicate(self.screen())
            {
                if let Some(recording) = &mut self.recording {
                    recording.point(label);
                }
                eprintln!(
                    "{label}: cursor={:?}, screen={:?}",
                    self.screen().cursor_position(),
                    self.screen().contents()
                );
                return;
            }
            assert!(
                Instant::now() < deadline,
                "{label}: screen timeout; cursor={:?}; screen={:?}; raw={:?}",
                self.screen().cursor_position(),
                self.screen().contents(),
                String::from_utf8_lossy(&self.raw)
            );
        }
    }

    fn read_output(&mut self) {
        let mut poll = libc::pollfd {
            fd: self.master.as_raw_fd(),
            events: libc::POLLIN,
            revents: 0,
        };
        let result = unsafe { libc::poll(&mut poll, 1, 10) };
        if result < 0 && io::Error::last_os_error().kind() == io::ErrorKind::Interrupted {
            return;
        }
        assert!(
            result >= 0,
            "poll screen PTY: {}",
            io::Error::last_os_error()
        );
        if result == 0 {
            return;
        }
        let mut bytes = [0; 8192];
        match self.master.read(&mut bytes) {
            Ok(0) => panic!("screen PTY closed unexpectedly"),
            Ok(count) => {
                if let Some(recording) = &mut self.recording {
                    recording.bytes("output", &bytes[..count]);
                }
                self.raw.extend_from_slice(&bytes[..count]);
                self.parser.process(&bytes[..count]);
                self.last_output = Instant::now();
            }
            Err(error)
                if matches!(
                    error.kind(),
                    io::ErrorKind::WouldBlock | io::ErrorKind::Interrupted
                ) => {}
            Err(error) => panic!("screen PTY read: {error}"),
        }
    }

    pub(crate) fn finish(self) {
        self.finish_with_input(b"exit\n", 0);
    }

    pub(crate) fn finish_with_input(mut self, input: &[u8], expected_code: i32) {
        self.send(input);
        let status = self
            .child
            .wait_timeout(DEADLINE)
            .expect("wait screen shell")
            .expect("screen shell exit timeout");
        assert_eq!(status.code(), Some(expected_code), "screen shell exit");
        let restored = read_termios(&self.terminal);
        let original = &self.original_termios;
        assert_eq!(restored.c_iflag, original.c_iflag, "input flags");
        assert_eq!(restored.c_oflag, original.c_oflag, "output flags");
        assert_eq!(restored.c_cflag, original.c_cflag, "control flags");
        assert_eq!(restored.c_lflag, original.c_lflag, "local flags");
        assert_eq!(restored.c_line, original.c_line, "line discipline");
        assert_eq!(restored.c_cc, original.c_cc, "control characters");
        assert_eq!(restored.c_ispeed, original.c_ispeed, "input speed");
        assert_eq!(restored.c_ospeed, original.c_ospeed, "output speed");
        assert_eq!(
            unsafe { libc::fcntl(self.terminal.as_raw_fd(), libc::F_GETFL) },
            self.original_flags,
            "parent terminal file flags"
        );
        if self.recording.is_some() {
            let mut bytes = [0; 8192];
            loop {
                match self.master.read(&mut bytes) {
                    Ok(0) => break,
                    Ok(count) => {
                        self.recording
                            .as_mut()
                            .unwrap()
                            .bytes("output", &bytes[..count]);
                    }
                    Err(error) if error.kind() == io::ErrorKind::Interrupted => continue,
                    Err(error)
                        if error.kind() == io::ErrorKind::WouldBlock
                            || error.raw_os_error() == Some(libc::EIO) =>
                    {
                        break
                    }
                    Err(error) => panic!("drain closed recording PTY: {error}"),
                }
            }
            self.recording.take().unwrap().emit(true, status.code());
        }
    }
}

impl Drop for TerminalSession {
    fn drop(&mut self) {
        let recording = self.recording.take();
        if self.child.try_wait().ok().flatten().is_none() {
            unsafe {
                libc::kill(self.child.id() as i32, libc::SIGTERM);
            }
            if self
                .child
                .wait_timeout(Duration::from_secs(1))
                .ok()
                .flatten()
                .is_none()
            {
                unsafe {
                    libc::kill(-(self.child.id() as i32), libc::SIGKILL);
                }
                let _ = self.child.wait_timeout(Duration::from_secs(1));
            }
        }
        if let Some(recording) = recording {
            recording.emit(false, None);
        }
    }
}

fn signal(pid: i32, signal: libc::c_int) {
    assert_eq!(unsafe { libc::kill(pid, signal) }, 0, "signal {pid}");
}

fn process_state(pid: i32) -> char {
    read_state(&format!("/proc/{pid}/stat"))
}

/// Whether every thread of the process is stopped by a job-control signal.
fn all_threads_stopped(pid: i32) -> bool {
    fs::read_dir(format!("/proc/{pid}/task"))
        .expect("list threads")
        .all(|thread| {
            let stat = thread.expect("read thread entry").path().join("stat");
            read_state(&stat.to_string_lossy()) == 'T'
        })
}

fn read_state(path: &str) -> char {
    let stat = fs::read_to_string(path).expect("read process state");
    let (_, fields) = stat.rsplit_once(") ").expect("process state field");
    fields.chars().next().expect("process state")
}

/// Waits until `condition` has held for one `QUIET` period without a break.
fn wait_steady(label: &str, condition: impl Fn() -> bool) {
    let deadline = Instant::now() + DEADLINE;
    let mut since = None;
    loop {
        if !condition() {
            since = None;
        } else if since.get_or_insert_with(Instant::now).elapsed() >= QUIET {
            return;
        }
        assert!(Instant::now() < deadline, "{label}: timeout");
        std::thread::sleep(Duration::from_millis(2));
    }
}

fn read_termios(terminal: &File) -> libc::termios {
    let mut value = unsafe { std::mem::zeroed::<libc::termios>() };
    assert_eq!(
        unsafe { libc::tcgetattr(terminal.as_raw_fd(), &mut value) },
        0
    );
    value
}
