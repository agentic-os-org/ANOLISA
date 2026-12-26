use super::*;
#[cfg(target_os = "linux")]
use crate::support::terminal_screen::TerminalSession;
use ratatui::text::Span;
#[cfg(target_os = "linux")]
use std::time::Instant;

#[test]
fn installed_cosh_help_is_readonly_localized_and_independent_of_shell() {
    for (name, saved, override_language, expected) in [
        ("empty", None, None, "Launch options"),
        ("saved", Some("zh-CN"), None, "启动选项"),
        ("override", Some("zh-CN"), Some("en-US"), "Launch options"),
        ("unsafe", None, None, "Launch options"),
    ] {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("home");
        let config_dir = home.join(".copilot-shell");
        let config_path = config_dir.join("config.toml");
        let original = saved.map(|language| format!("[ui]\nlanguage = \"{language}\"\n"));
        if let Some(content) = &original {
            fs::create_dir_all(&config_dir).unwrap();
            fs::write(&config_path, content).unwrap();
        } else if name == "unsafe" {
            fs::create_dir_all(&config_dir).unwrap();
            nix::unistd::mkfifo(
                &config_path,
                nix::sys::stat::Mode::from_bits_truncate(0o600),
            )
            .unwrap();
        }
        let mut command = Command::new(env!("CARGO_BIN_EXE_cosh-shell"));
        command
            .arg0("cosh")
            .arg("--help")
            .env_clear()
            .env("HOME", &home)
            .env("LANG", "en_US.UTF-8")
            .env("TERM", "dumb")
            .env(
                "COSH_SHELL_DEFAULT_SHELL",
                root.path().join("missing-shell"),
            )
            .stdin(Stdio::null())
            .stdout(Stdio::piped())
            .stderr(Stdio::piped());
        if let Some(language) = override_language {
            command.env("COSH_SHELL_LANG", language);
        }
        let child = command.spawn().unwrap();
        let output = crate::support::raw_cli::wait_for_raw_cli_output(child);
        assert!(output.status.success(), "{name}: {output:?}");
        assert!(output.stderr.is_empty(), "{name}: {output:?}");
        let text = String::from_utf8(output.stdout).unwrap();
        for entry in [expected, "Usage: cosh", "--ask", "cosh guide", "/help"] {
            assert!(text.contains(entry), "{name}: missing {entry}: {text}");
        }
        for internal in ["\x1b", "interactive-demo", "--__", "host-demo"] {
            assert!(!text.contains(internal), "{name}: {text}");
        }
        if let Some(content) = original {
            assert_eq!(fs::read_to_string(&config_path).unwrap(), content);
        }
        if name == "empty" {
            assert!(!home.exists(), "help created user state");
        } else {
            assert_eq!(fs::read_dir(&home).unwrap().count(), 1);
            assert_eq!(fs::read_dir(&config_dir).unwrap().count(), 1);
        }
    }
}

#[test]
#[cfg(target_os = "linux")]
fn interactive_guide_initializes_private_diagnostic_log() {
    verify_guide_exit(None);
}

#[test]
#[cfg(target_os = "linux")]
fn guide_sigterm_restores_the_terminal_and_screen() {
    verify_guide_exit(Some(nix::libc::SIGTERM));
}

/// H02/H04: opening AI management from the wizard must never fall back to a
/// working shell, even when the configured core cannot be trusted.
#[test]
#[cfg(target_os = "linux")]
fn guide_ai_action_refuses_an_untrusted_core_without_starting_a_shell() {
    use std::io::Read;
    use std::os::fd::AsRawFd;
    use std::os::unix::fs::PermissionsExt;

    let root = tempfile::tempdir().unwrap();
    let sentinel = root.path().join("core-executed");
    let fake_core = root.path().join("cosh-core");
    fs::write(
        &fake_core,
        format!("#!/bin/sh\ntouch {}\nexec /bin/sh\n", sentinel.display()),
    )
    .unwrap();
    fs::set_permissions(&fake_core, fs::Permissions::from_mode(0o755)).unwrap();

    let size = nix::libc::winsize {
        ws_row: 24,
        ws_col: 80,
        ws_xpixel: 0,
        ws_ypixel: 0,
    };
    let pty = nix::pty::openpty(Some(&size), None).unwrap();
    let mut master = fs::File::from(pty.master);
    let slave = fs::File::from(pty.slave);
    let flags = unsafe { nix::libc::fcntl(master.as_raw_fd(), nix::libc::F_GETFL) };
    assert_eq!(
        unsafe {
            nix::libc::fcntl(
                master.as_raw_fd(),
                nix::libc::F_SETFL,
                flags | nix::libc::O_NONBLOCK,
            )
        },
        0
    );
    let mut command = Command::new(env!("CARGO_BIN_EXE_cosh-shell"));
    command
        .arg0("cosh")
        .arg("guide")
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("HOME", root.path())
        .env("TERM", "xterm-256color")
        .env("COSH_SHELL_LANG", "en-US")
        .env("COSH_CORE_PATH", &fake_core)
        .stdin(Stdio::from(slave.try_clone().unwrap()))
        .stdout(Stdio::from(slave.try_clone().unwrap()))
        .stderr(Stdio::from(slave.try_clone().unwrap()));
    unsafe {
        command.pre_exec(|| {
            if nix::libc::setsid() < 0
                || nix::libc::ioctl(nix::libc::STDIN_FILENO, nix::libc::TIOCSCTTY as _, 0) < 0
            {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = command.spawn().unwrap();
    drop(command);
    drop(slave);

    let mut raw = Vec::new();
    let mut buffer = [0u8; 4096];
    // Ratatui paints cells in fragments, so assertions read a rendered screen
    // rather than looking for contiguous text in the raw byte stream.
    let mut terminal = vt100::Parser::new(24, 80, 0);
    assert!(
        pump_until(
            &mut master,
            &mut buffer,
            &mut raw,
            &mut terminal,
            "Cosh setup and getting started",
            20
        ),
        "wizard did not start: {}",
        String::from_utf8_lossy(&raw)
    );
    // Home opens on the quick guide; two steps down reach AI service, open it,
    // then pick the management row (the first row only shows how to ask).
    master.write_all(b"\x1b[B\x1b[B\r").unwrap();
    assert!(
        pump_until(
            &mut master,
            &mut buffer,
            &mut raw,
            &mut terminal,
            "Manage AI services",
            10
        ),
        "AI page not reached:\n{}",
        terminal.screen().contents()
    );
    master.write_all(b"\x1b[B\r").unwrap();
    let refused = pump_until(
        &mut master,
        &mut buffer,
        &mut raw,
        &mut terminal,
        "failed the identity check",
        15,
    );
    let descendants = linux_descendant_programs(child.id());
    let _ = master.write_all(b"\x1b\x1b");
    let exit_deadline = std::time::Instant::now() + Duration::from_secs(10);
    let mut status = None;
    while std::time::Instant::now() < exit_deadline {
        if let Ok(count) = master.read(&mut buffer) {
            raw.extend_from_slice(&buffer[..count]);
        }
        status = child.try_wait().unwrap();
        if status.is_some() {
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    if status.is_none() {
        let _ = child.kill();
    }
    let status = child.wait().unwrap();
    let output = String::from_utf8_lossy(&raw).to_string();
    assert!(refused, "untrusted core was not refused:\n{output}");
    assert!(
        !sentinel.exists(),
        "the wizard executed an untrusted core override"
    );
    assert!(
        !descendants
            .iter()
            .any(|program| matches!(program.as_str(), "bash" | "zsh" | "sh" | "cosh")),
        "wizard started a working shell: {descendants:?}"
    );
    assert!(status.success(), "{status}");
}

#[cfg(target_os = "linux")]
fn pump_until(
    master: &mut fs::File,
    buffer: &mut [u8],
    raw: &mut Vec<u8>,
    terminal: &mut vt100::Parser,
    until: &str,
    seconds: u64,
) -> bool {
    use std::io::Read;

    let deadline = std::time::Instant::now() + Duration::from_secs(seconds);
    while std::time::Instant::now() < deadline {
        match master.read(buffer) {
            Ok(0) => break,
            Ok(count) => {
                raw.extend_from_slice(&buffer[..count]);
                terminal.process(&buffer[..count]);
            }
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(20));
            }
            Err(_) => break,
        }
        if terminal.screen().contents().contains(until) {
            return true;
        }
    }
    false
}

#[cfg(target_os = "linux")]
fn linux_descendant_programs(root_pid: u32) -> Vec<String> {
    let mut pending = vec![root_pid];
    let mut programs = Vec::new();
    while let Some(pid) = pending.pop() {
        let Ok(children) = fs::read_to_string(format!("/proc/{pid}/task/{pid}/children")) else {
            continue;
        };
        for token in children.split_whitespace() {
            let Ok(child_pid) = token.parse::<u32>() else {
                continue;
            };
            if let Ok(comm) = fs::read_to_string(format!("/proc/{child_pid}/comm")) {
                programs.push(comm.trim().to_string());
            }
            pending.push(child_pid);
        }
    }
    programs
}

#[cfg(target_os = "linux")]
fn verify_guide_exit(signal: Option<i32>) {
    use std::io::Read;
    use std::os::fd::AsRawFd;
    use std::os::unix::process::ExitStatusExt;

    let root = tempfile::tempdir().unwrap();
    let size = nix::libc::winsize {
        ws_row: 24,
        ws_col: 80,
        ws_xpixel: 0,
        ws_ypixel: 0,
    };
    let pty = nix::pty::openpty(Some(&size), None).unwrap();
    let mut master = fs::File::from(pty.master);
    let slave = fs::File::from(pty.slave);
    let original_termios = nix::sys::termios::tcgetattr(&slave).unwrap();
    let original_flags = unsafe { nix::libc::fcntl(slave.as_raw_fd(), nix::libc::F_GETFL) };
    assert!(original_flags >= 0);
    let flags = unsafe { nix::libc::fcntl(master.as_raw_fd(), nix::libc::F_GETFL) };
    assert!(flags >= 0);
    assert_eq!(
        unsafe {
            nix::libc::fcntl(
                master.as_raw_fd(),
                nix::libc::F_SETFL,
                flags | nix::libc::O_NONBLOCK,
            )
        },
        0
    );
    let mut command = Command::new(env!("CARGO_BIN_EXE_cosh-shell"));
    command
        .arg0("cosh")
        .arg("guide")
        .env_clear()
        .env("PATH", "/usr/bin:/bin")
        .env("HOME", root.path())
        .env("TERM", "xterm-256color")
        .env("COSH_SHELL_LANG", "en-US")
        .stdin(Stdio::from(slave.try_clone().unwrap()))
        .stdout(Stdio::from(slave.try_clone().unwrap()))
        .stderr(Stdio::from(slave.try_clone().unwrap()));
    unsafe {
        command.pre_exec(|| {
            if nix::libc::setsid() < 0
                || nix::libc::ioctl(nix::libc::STDIN_FILENO, nix::libc::TIOCSCTTY as _, 0) < 0
            {
                return Err(std::io::Error::last_os_error());
            }
            Ok(())
        });
    }
    let mut child = command.spawn().unwrap();
    drop(command);
    let deadline = std::time::Instant::now() + Duration::from_secs(15);
    let mut raw = Vec::new();
    let mut buffer = [0u8; 4096];
    let mut ready = false;
    while std::time::Instant::now() < deadline {
        match master.read(&mut buffer) {
            Ok(0) => break,
            Ok(count) => raw.extend_from_slice(&buffer[..count]),
            Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                thread::sleep(Duration::from_millis(20));
            }
            Err(_) => break,
        }
        if String::from_utf8_lossy(&raw).contains("Cosh setup and getting started") {
            ready = true;
            break;
        }
    }
    if ready {
        if let Some(signal) = signal {
            let _ = unsafe { nix::libc::kill(child.id() as i32, signal) };
        } else {
            let _ = master.write_all(b"q");
        }
    }
    let deadline = std::time::Instant::now() + Duration::from_secs(5);
    let mut status = None;
    while std::time::Instant::now() < deadline {
        if let Ok(count) = master.read(&mut buffer) {
            raw.extend_from_slice(&buffer[..count]);
        }
        status = child.try_wait().unwrap();
        if status.is_some() {
            break;
        }
        thread::sleep(Duration::from_millis(20));
    }
    if status.is_some() {
        for _ in 0..32 {
            match master.read(&mut buffer) {
                Ok(0) | Err(_) => break,
                Ok(count) => raw.extend_from_slice(&buffer[..count]),
            }
        }
    }
    let restored_termios = nix::sys::termios::tcgetattr(&slave).unwrap();
    let restored_flags = unsafe { nix::libc::fcntl(slave.as_raw_fd(), nix::libc::F_GETFL) };
    drop(master);
    if status.is_none() {
        let _ = child.kill();
        assert!(
            child
                .wait_timeout(Duration::from_secs(5))
                .unwrap()
                .is_some(),
            "guide could not be reaped after forced termination"
        );
    }
    child.wait().unwrap();
    assert!(
        ready,
        "guide did not become ready: {}",
        String::from_utf8_lossy(&raw)
    );
    let status = status.expect("guide did not exit before the deadline");
    if let Some(signal) = signal {
        assert_eq!(status.signal(), Some(signal));
    } else {
        assert!(status.success(), "{status}");
    }
    assert_eq!(restored_termios, original_termios);
    assert_eq!(restored_flags, original_flags);
    let output = String::from_utf8_lossy(&raw);
    let enter = output
        .rfind("\x1b[?1049h")
        .expect("guide did not enter the alternate screen");
    let leave = output
        .rfind("\x1b[?1049l")
        .expect("guide did not leave the alternate screen");
    let hide = output
        .rfind("\x1b[?25l")
        .expect("guide did not hide the cursor");
    let show = output
        .rfind("\x1b[?25h")
        .expect("guide did not show the cursor");
    assert!(leave > enter, "alternate screen was not restored");
    assert!(show > hide, "cursor was not restored");
    let log_dir = root.path().join(".copilot-shell/logs");
    let log = fs::read_dir(&log_dir)
        .into_iter()
        .flatten()
        .flatten()
        .filter(|entry| {
            entry
                .file_name()
                .to_string_lossy()
                .starts_with("cosh-shell.log.")
        })
        .filter_map(|entry| fs::read_to_string(entry.path()).ok())
        .collect::<String>();
    assert!(
        log.contains("guide wizard starting"),
        "interactive guide left no startup log: {log}"
    );
    assert_eq!(
        fs::metadata(log_dir).unwrap().permissions().mode() & 0o777,
        0o700
    );
}

// POSIX PTY driving so these cases also run on macOS.
struct GuidePty {
    master: fs::File,
    child: std::process::Child,
    raw: Vec<u8>,
    buffer: [u8; 4096],
    _root: tempfile::TempDir,
}

impl GuidePty {
    fn spawn() -> Self {
        // Guide admits only native executables; run-test-gates.sh builds this sibling before raw_cli.
        let core = Path::new(env!("CARGO_BIN_EXE_cosh-shell"))
            .parent()
            .expect("binary directory")
            .join("cosh-core");
        assert!(
            core.is_file(),
            "build the core first: cargo build -p cosh-core --bin cosh-core ({})",
            core.display()
        );
        Self::spawn_with_core(&core)
    }

    fn spawn_with_core(core: &Path) -> Self {
        Self::spawn_with_core_env(core, &[])
    }

    fn spawn_with_core_env(core: &Path, env: &[(&str, &str)]) -> Self {
        use std::os::fd::AsRawFd;

        let root = tempfile::tempdir().unwrap();
        let size = nix::libc::winsize {
            ws_row: 24,
            ws_col: 80,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        let pty = nix::pty::openpty(Some(&size), None).unwrap();
        let master = fs::File::from(pty.master);
        let slave = fs::File::from(pty.slave);
        let flags = unsafe { nix::libc::fcntl(master.as_raw_fd(), nix::libc::F_GETFL) };
        assert_eq!(
            unsafe {
                nix::libc::fcntl(
                    master.as_raw_fd(),
                    nix::libc::F_SETFL,
                    flags | nix::libc::O_NONBLOCK,
                )
            },
            0
        );
        let mut command = Command::new(env!("CARGO_BIN_EXE_cosh-shell"));
        command
            .arg0("cosh")
            .arg("guide")
            .env_clear()
            .env("PATH", "/usr/bin:/bin")
            .env("HOME", root.path())
            .env("TERM", "xterm-256color")
            .env("COSH_SHELL_LANG", "en-US")
            .env("COSH_CORE_PATH", core)
            .envs(env.iter().copied())
            .stdin(Stdio::from(slave.try_clone().unwrap()))
            .stdout(Stdio::from(slave.try_clone().unwrap()))
            .stderr(Stdio::from(slave.try_clone().unwrap()));
        unsafe {
            command.pre_exec(|| {
                if nix::libc::setsid() < 0
                    || nix::libc::ioctl(nix::libc::STDIN_FILENO, nix::libc::TIOCSCTTY as _, 0) < 0
                {
                    return Err(std::io::Error::last_os_error());
                }
                Ok(())
            });
        }
        let child = command.spawn().unwrap();
        drop(command);
        drop(slave);
        Self {
            master,
            child,
            raw: Vec::new(),
            buffer: [0u8; 4096],
            _root: root,
        }
    }

    fn drain(&mut self, millis: u64) {
        use std::io::Read;
        let deadline = std::time::Instant::now() + Duration::from_millis(millis);
        while std::time::Instant::now() < deadline {
            match self.master.read(&mut self.buffer) {
                Ok(0) => break,
                Ok(count) => self.raw.extend_from_slice(&self.buffer[..count]),
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(_) => break,
            }
        }
    }

    fn pump(&mut self, marker: &str) -> bool {
        self.pump_from(0, marker)
    }

    fn pump_from(&mut self, start: usize, marker: &str) -> bool {
        use std::io::Read;
        let deadline = std::time::Instant::now() + Duration::from_secs(20);
        while std::time::Instant::now() < deadline {
            match self.master.read(&mut self.buffer) {
                Ok(0) => break,
                Ok(count) => self.raw.extend_from_slice(&self.buffer[..count]),
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    thread::sleep(Duration::from_millis(20));
                }
                Err(_) => break,
            }
            if String::from_utf8_lossy(&self.raw[start..]).contains(marker) {
                return true;
            }
        }
        false
    }

    fn send(&mut self, bytes: &[u8]) {
        let _ = self.master.write_all(bytes);
    }

    fn open_ai_management(&mut self) {
        assert!(
            self.pump("Cosh setup and getting started"),
            "guide home did not render: {}",
            String::from_utf8_lossy(&self.raw)
        );
        self.send(b"\x1b[B\x1b[B\r");
        assert!(
            self.wait_screen("Current AI service:"),
            "AI page did not render: {}",
            String::from_utf8_lossy(&self.raw)
        );
        self.drain(400);
        let contents = self.guide_screen();
        if !contents.lines().any(|line| {
            line.trim_start().starts_with("> Manage AI services")
                || line.trim_start().starts_with("> Configure an AI service")
        }) {
            self.send(b"\x1b[B");
        }
        self.send(b"\r");
        assert!(
            self.pump("Provider Management"),
            "AI management did not open: {}",
            String::from_utf8_lossy(&self.raw)
        );
    }

    fn guide_screen(&self) -> String {
        let mut screen = vt100::Parser::new(24, 80, 0);
        screen.process(&self.raw);
        screen.screen().contents()
    }

    fn wait_screen(&mut self, marker: &str) -> bool {
        let deadline = std::time::Instant::now() + Duration::from_secs(20);
        while std::time::Instant::now() < deadline {
            self.drain(40);
            if self.guide_screen().contains(marker) {
                return true;
            }
        }
        false
    }

    fn focus_auth_option(&mut self, label: &str) {
        for _ in 0..12 {
            self.drain(300);
            if self
                .guide_screen()
                .lines()
                .any(|line| line.contains("> [") && line.contains(label))
            {
                return;
            }
            self.send(b"\x1b[B");
        }
        panic!("did not focus {label}: {}", self.guide_screen());
    }

    fn resize(&mut self, rows: u16, cols: u16) {
        use std::os::fd::AsRawFd;
        let size = nix::libc::winsize {
            ws_row: rows,
            ws_col: cols,
            ws_xpixel: 0,
            ws_ypixel: 0,
        };
        assert_eq!(
            unsafe { nix::libc::ioctl(self.master.as_raw_fd(), nix::libc::TIOCSWINSZ as _, &size) },
            0
        );
        let _ = unsafe { nix::libc::kill(self.child.id() as i32, nix::libc::SIGWINCH) };
    }

    fn signal(&mut self, signal: i32) {
        let _ = unsafe { nix::libc::kill(self.child.id() as i32, signal) };
    }

    fn wait_exit(&mut self, secs: u64) -> Option<std::process::ExitStatus> {
        let deadline = std::time::Instant::now() + Duration::from_secs(secs);
        while std::time::Instant::now() < deadline {
            self.drain(40);
            if let Some(status) = self.child.try_wait().unwrap() {
                self.drain(120);
                return Some(status);
            }
        }
        None
    }

    fn finish(mut self) -> String {
        self.send(b"\x04");
        self.drain(900);
        self.send(b"\x1b");
        self.drain(300);
        self.send(b"q");
        let deadline = std::time::Instant::now() + Duration::from_secs(10);
        let mut status = None;
        while std::time::Instant::now() < deadline {
            self.drain(40);
            status = self.child.try_wait().unwrap();
            if status.is_some() {
                break;
            }
        }
        if status.is_none() {
            let _ = self.child.kill();
            let _ = self.child.wait();
            panic!(
                "guide did not exit within 10s of the quit keys: {}",
                String::from_utf8_lossy(&self.raw)
            );
        }
        let status = status.expect("exit status");
        let output = String::from_utf8_lossy(&self.raw).to_string();
        assert!(
            status.success(),
            "guide exited unexpectedly: {status}\n{output}"
        );
        output
    }
}

impl Drop for GuidePty {
    fn drop(&mut self) {
        // An assertion can unwind before finish(), so the child must not outlive the test.
        if let Ok(None) = self.child.try_wait() {
            let _ = self.child.kill();
            let _ = self.child.wait();
        }
    }
}

#[cfg(target_os = "linux")]
#[test]
fn review_initial_state_failure_returns_to_overview_and_preserves_the_error() {
    let mut pty = GuidePty::spawn_with_core(Path::new("/usr/bin/false"));
    assert!(pty.wait_screen("Cosh setup and getting started"));
    pty.send(b"\x1b[B\x1b[B\r");
    assert!(pty.wait_screen("Current AI service:"));
    pty.send(b"\x1b[B\r");
    assert!(pty.pump("Auth unavailable"));
    assert!(
        pty.wait_screen("Not completed:"),
        "management initialization failed without returning its result: {}",
        pty.guide_screen()
    );
    assert!(pty.guide_screen().contains("Current AI service:"));
    pty.send(b"q");
    assert!(pty.wait_exit(10).is_some_and(|status| status.success()));
    let output = String::from_utf8_lossy(&pty.raw);
    let receipt = output.rsplit_once("\x1b[?1049l").unwrap().1;
    assert_eq!(receipt.matches("Not completed:").count(), 1);
    assert!(receipt.contains("Not completed:"), "{receipt}");
    assert!(!receipt.contains("No configuration changed"), "{receipt}");
    assert!(!receipt.contains("Cancelled"), "{receipt}");
}

#[test]
fn guide_ai_management_keeps_a_single_alternate_screen_session() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    let output = pty.finish();
    assert_eq!(
        output.matches("\x1b[?1049h").count(),
        1,
        "guide entered the alternate screen more than once: {output}"
    );
    assert_eq!(
        output.matches("\x1b[?1049l").count(),
        1,
        "AI management handed the alternate screen back to Bash: {output}"
    );
}

#[test]
fn navigation_review_quick_guide_prints_the_example_once_after_leaving_the_screen() {
    let mut pty = GuidePty::spawn();
    assert!(pty.pump("Cosh setup and getting started"));
    pty.send(b"\r");
    assert!(pty.pump("Ask from Bash or zsh"));
    pty.send(b"\r");
    assert!(pty.wait_exit(10).is_some_and(|status| status.success()));
    let output = String::from_utf8_lossy(&pty.raw);
    let (_, receipt) = output
        .rsplit_once("\x1b[?1049l")
        .expect("terminal restored");
    assert_eq!(
        receipt.matches("cosh --ask 'Why is my disk full?'").count(),
        1,
        "{receipt}"
    );
    assert!(receipt.contains("Already in Cosh? Type:"), "{receipt}");
    assert!(!receipt.contains("Agent reply"), "{receipt}");
}

#[test]
fn navigation_review_hosted_home_preserves_ai_focus_and_quiet_exit() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    pty.send(b"\x1bOQ");
    assert!(pty.wait_screen("Cosh setup and getting started"));
    pty.drain(200);
    assert!(pty
        .guide_screen()
        .lines()
        .any(|line| line.trim_start().starts_with("> AI service")));
    pty.send(b"q");
    assert!(pty.wait_exit(10).is_some_and(|status| status.success()));
    let output = String::from_utf8_lossy(&pty.raw);
    let (_, receipt) = output
        .rsplit_once("\x1b[?1049l")
        .expect("terminal restored");
    assert!(
        !receipt.contains("Cancelled") && !receipt.contains("No configuration changed"),
        "{receipt}"
    );
}

#[test]
fn navigation_review_hosted_first_field_uses_one_discard_gate_for_all_destinations() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    pty.focus_auth_option("Add AI service");
    pty.send(b"\r");
    assert!(pty.pump("Choose an AI service to add"));
    pty.focus_auth_option("OpenAI Compatible");
    let before = pty.raw.len();
    pty.send(b"\r");
    assert!(pty.pump_from(before, "OpenAI Compatible"));
    pty.send(b"hq");
    assert!(pty.pump_from(before, "> hq"));
    for (bytes, destination) in [
        (b"\x1b".as_slice(), "service template list"),
        (b"\x1b[12~".as_slice(), "guide home"),
        (b"\x04".as_slice(), "AI service overview"),
    ] {
        pty.send(bytes);
        assert!(pty.wait_screen("Discard unsaved changes?"));
        pty.drain(200);
        let view = pty.guide_screen();
        let compact = |text: &str| {
            text.chars()
                .filter(|ch| !ch.is_whitespace())
                .collect::<String>()
        };
        assert!(compact(&view).contains(&compact(destination)), "{view}");
        assert!(view.contains("> Continue editing"), "{view}");
        pty.send(b"\x1b");
        assert!(pty.wait_screen("> hq"), "draft was lost");
    }
    pty.send(b"\x04");
    pty.drain(300);
    pty.send(b"\x1b[A\r");
    assert!(pty.wait_screen("Current AI service:"));
    let output = pty.finish();
    assert!(
        !output.contains("Checking the result"),
        "draft was submitted"
    );
}

#[test]
fn guide_ecs_authorization_wait_honors_navigation_shortcuts() {
    let fixture = tempfile::tempdir().unwrap();
    let core = fixture.path().join("core");
    write_executable(&core.with_extension("sh"), super::auth_ecs::CORE);
    // Guide admits native executables, so launch the registry fixture through one.
    let mut compiler = Command::new("rustc")
        .args(["--crate-name", "guide_ecs_core_fixture", "-o"])
        .arg(&core)
        .arg("-")
        .stdin(Stdio::piped())
        .spawn()
        .unwrap();
    compiler
        .stdin
        .take()
        .unwrap()
        .write_all(
            br#"
use std::{env, os::unix::process::CommandExt, process::Command};

fn main() -> std::io::Result<()> {
    let script = env::current_exe()?.with_extension("sh");
    Err(Command::new(script).args(env::args_os().skip(1)).exec())
}
"#,
        )
        .unwrap();
    assert!(compiler.wait().unwrap().success());
    fs::set_permissions(&core, fs::Permissions::from_mode(0o755)).unwrap();
    for (key, bytes, destination) in [
        (
            "F2",
            b"\x1bOQ".as_slice(),
            Some("Cosh setup and getting started"),
        ),
        ("h", b"h".as_slice(), Some("Cosh setup and getting started")),
        ("Ctrl-D", b"\x04".as_slice(), Some("Current AI service:")),
        ("q", b"q".as_slice(), None),
    ] {
        let log = fixture.path().join(key);
        let mut pty = GuidePty::spawn_with_core_env(
            &core,
            &[
                ("AUTH_REGISTRY_LOG", log.to_str().unwrap()),
                ("AUTH_WAIT_ONCE", "always"),
            ],
        );
        pty.open_ai_management();
        pty.focus_auth_option("Add AI service");
        pty.send(b"\r");
        assert!(pty.wait_screen("Choose an AI service to add"));
        pty.focus_auth_option("Aliyun Authentication");
        pty.send(b"\r");
        assert!(
            pty.wait_screen("Waiting for ECS RAM Role authorization"),
            "{key} never reached the authorization wait: {}",
            pty.guide_screen()
        );
        pty.send(bytes);
        if let Some(destination) = destination {
            assert!(
                pty.wait_screen(destination),
                "{key} did not return to {destination}: {}",
                pty.guide_screen()
            );
            pty.send(b"q");
        }
        assert!(
            pty.wait_exit(10).is_some_and(|status| status.success()),
            "{key} did not restore the terminal: {}",
            pty.guide_screen()
        );
        assert!(String::from_utf8_lossy(&pty.raw).contains("\x1b[?1049l"));
        let requests = fs::read_to_string(log).unwrap();
        assert!(requests.contains(r#""action":"verify""#), "{requests}");
        assert!(!requests.contains(r#""action":"configure""#), "{requests}");
    }
}

#[cfg(target_os = "linux")]
#[test]
fn goal_compatibility_guide_returns_to_the_existing_cosh_session() {
    let binary = env!("CARGO_BIN_EXE_cosh-shell");
    let quoted_binary = format!("'{}'", binary.replace('\'', "'\\''"));
    let compact = |text: &str| {
        text.chars()
            .filter(|character| !character.is_whitespace())
            .collect::<String>()
    };
    for shell in ["bash", "zsh"] {
        for (language, title, quick) in [
            (
                "en-US",
                "Cosh setup and getting started",
                "Ask from Bash or zsh",
            ),
            ("zh-CN", "Cosh 配置与入门", "在 Bash 或 zsh 提问"),
        ] {
            for (cols, rows) in [(40, 16), (80, 24)] {
                let mut terminal = TerminalSession::spawn_for_shell_with_env(
                    shell,
                    "enhanced",
                    cols,
                    &[("COSH_SHELL_LANG", language)],
                );
                terminal.resize_to(rows, cols);
                terminal.send(
                    format!("COSH_SHELL_LANG={language} {quoted_binary} guide; printf 'GUIDE_%s\\n' COSH_RETURNED\n").as_bytes(),
                );
                terminal.wait_screen("Guide opened inside Cosh", |screen| {
                    compact(&screen.contents()).contains(&compact(title))
                });
                terminal.send(b"\r");
                terminal.wait_screen("Quick guide inside Cosh", |screen| {
                    compact(&screen.contents()).contains(&compact(quick))
                });
                terminal.send(b"\x1bOQ");
                terminal.wait_screen("F2 home inside Cosh", |screen| {
                    compact(&screen.contents()).contains(&compact(title))
                });
                terminal.send(b"q");
                terminal.wait_screen("Guide returns to the caller", |screen| {
                    screen
                        .contents()
                        .lines()
                        .any(|line| line.trim() == "GUIDE_COSH_RETURNED")
                        && screen.contents().trim_end().ends_with("screen$")
                });
                terminal.send(b"printf 'COSH_SESSION_%s\\n' CONTINUES\n");
                terminal.wait_screen("Original Cosh still accepts input", |screen| {
                    screen
                        .contents()
                        .lines()
                        .any(|line| line.trim() == "COSH_SESSION_CONTINUES")
                        && screen.contents().trim_end().ends_with("screen$")
                });
                let output = terminal.raw_output();
                assert_eq!(output.matches("\x1b[?1049h").count(), 1, "{output}");
                assert_eq!(output.matches("\x1b[?1049l").count(), 1, "{output}");
                let receipt = output.rsplit_once("\x1b[?1049l").unwrap().1;
                assert!(!receipt.contains("No configuration changed"), "{receipt}");
                assert!(!receipt.contains("Cancelled"), "{receipt}");
                assert!(!receipt.contains("未更改配置"), "{receipt}");
                assert!(!receipt.contains("已取消"), "{receipt}");
                terminal.finish();
            }
        }
    }
}

#[test]
fn guide_ai_management_repaints_on_resize_without_a_keypress() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    let before = pty.raw.len();
    pty.resize(30, 120);
    pty.drain(1500);
    let repaint = String::from_utf8_lossy(&pty.raw[before..]).to_string();
    assert!(
        repaint.contains("Provider Management"),
        "resize did not repaint the management panel without input: {repaint}"
    );
    let output = pty.finish();
    assert_eq!(
        output.matches("\x1b[?1049h").count(),
        1,
        "resize reopened the alternate screen: {output}"
    );
}

#[test]
fn guide_ai_management_fits_a_shrunk_window_without_a_keypress() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    let before = pty.raw.len();
    pty.resize(16, 40);
    pty.drain(1500);
    let repaint = String::from_utf8_lossy(&pty.raw[before..]).to_string();
    assert!(
        repaint.contains("Provider Management"),
        "shrinking did not repaint the management panel without input: {repaint}"
    );
    assert!(
        repaint.contains("Keys:"),
        "shrunk management panel lost its action hints: {repaint}"
    );
    let panel = repaint
        .split_once("\x1b[H\x1b[2J")
        .map(|(_, panel)| panel)
        .unwrap_or(&repaint);
    let lines: Vec<String> = panel
        .lines()
        .map(|line| {
            let mut plain = String::new();
            let mut chars = line.chars();
            while let Some(current) = chars.next() {
                if current == '\x1b' {
                    chars
                        .by_ref()
                        .take_while(|c| !c.is_ascii_alphabetic())
                        .count();
                    continue;
                }
                plain.push(current);
            }
            plain
        })
        .collect();
    assert!(
        lines.len() <= 16,
        "shrunk management panel used {} lines in a 16-row window: {lines:?}",
        lines.len()
    );
    for line in &lines {
        assert!(
            line.chars().count() <= 40,
            "shrunk management panel kept a wider layout: {line:?}"
        );
    }
    let output = pty.finish();
    assert_eq!(
        output.matches("\x1b[?1049h").count(),
        1,
        "shrinking reopened the alternate screen: {output}"
    );
}

#[test]
fn guide_ai_management_returns_to_the_wizard_on_sigint() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    let before = pty.raw.len();
    pty.signal(nix::libc::SIGINT);
    assert!(
        pty.pump_from(before, "Cancelled. No configuration changed."),
        "SIGINT during AI management did not repaint the wizard: {}",
        String::from_utf8_lossy(&pty.raw[before..])
    );
    let output = pty.finish();
    assert_eq!(
        output.matches("\x1b[?1049h").count(),
        1,
        "returning from AI management reopened the alternate screen: {output}"
    );
    assert_eq!(
        output.matches("\x1b[?1049l").count(),
        1,
        "returning from AI management handed the screen back to Bash: {output}"
    );
}

#[test]
fn guide_ai_management_restores_the_terminal_on_sigterm() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    pty.signal(nix::libc::SIGTERM);
    let status = pty.wait_exit(10);
    let output = String::from_utf8_lossy(&pty.raw).to_string();
    assert!(
        status.is_some(),
        "guide survived SIGTERM during AI management: {output}"
    );
    assert_eq!(
        output.matches("\x1b[?1049l").count(),
        1,
        "SIGTERM during AI management left the alternate screen behind: {output}"
    );
    let leave = output.rfind("\x1b[?1049l").expect("alternate screen exit");
    let show = output.rfind("\x1b[?25h").expect("cursor restore");
    assert!(
        show > leave,
        "SIGTERM during AI management did not restore the cursor: {output}"
    );
}

#[test]
fn guide_add_service_template_list_fits_a_16_row_window() {
    let mut pty = GuidePty::spawn();
    pty.open_ai_management();
    pty.resize(16, 40);
    pty.drain(1200);
    // A configured profile lists existing services first, so reach "Add AI service"
    // by the focused row's own text instead of assuming a menu position.
    let mut focused = false;
    for _ in 0..6 {
        let tail =
            String::from_utf8_lossy(&pty.raw[pty.raw.len().saturating_sub(2400)..]).to_string();
        if ansi_stripped(&tail)
            .lines()
            .any(|line| line.contains('>') && line.contains("Add AI service"))
        {
            focused = true;
            break;
        }
        pty.send(b"\x1b[B");
        pty.drain(500);
    }
    assert!(
        focused,
        "could not focus Add AI service: {}",
        String::from_utf8_lossy(&pty.raw)
    );
    let before = pty.raw.len();
    pty.send(b"\r");
    assert!(
        pty.pump_from(before, "Choose an AI service to add"),
        "Add AI service did not open the template list: {}",
        String::from_utf8_lossy(&pty.raw[before..])
    );
    pty.drain(900);
    let page = String::from_utf8_lossy(&pty.raw[before..]).to_string();
    assert!(
        page.contains("Keys:") && page.contains("Esc"),
        "template list kept question-style keys instead of navigation: {page}"
    );
    assert!(
        !page.contains("Enter send"),
        "template list still advertises the question send action: {page}"
    );
    assert!(
        card_rows(&page).is_some_and(|rows| (1..=15).contains(&rows)),
        "template card must be a complete bordered card of 1..=15 rows in a 16-row window, got {:?}: {page}",
        card_rows(&page)
    );

    let moved = pty.raw.len();
    pty.send(b"\x1b[B");
    pty.drain(900);
    let after = String::from_utf8_lossy(&pty.raw[moved..]).to_string();
    assert!(
        ansi_stripped(&after)
            .lines()
            .any(|line| line.contains("> [2]")),
        "Down did not move the template focus to the second choice: {after}"
    );
    assert!(
        card_rows(&after).is_some_and(|rows| (1..=15).contains(&rows)),
        "moving the focus must keep a complete bordered card of 1..=15 rows, got {:?}: {after}",
        card_rows(&after)
    );
    let output = pty.finish();
    assert_eq!(
        output.matches("\x1b[?1049h").count(),
        1,
        "the template list reopened the alternate screen: {output}"
    );
}

fn ansi_stripped(segment: &str) -> String {
    let mut plain = String::new();
    let mut chars = segment.chars();
    while let Some(current) = chars.next() {
        if current == '\x1b' {
            chars
                .by_ref()
                .take_while(|c| !c.is_ascii_alphabetic())
                .count();
            continue;
        }
        plain.push(current);
    }
    plain
}

/// Physical rows a freshly written panel card occupies, including its trailing newline.
///
/// The card is written from the top of the erased panel with one newline per line, so
/// this is exactly how many rows scroll past on a terminal of that height. `None` means
/// no complete bordered card was written, which must fail rather than read as zero rows.
fn card_rows(segment: &str) -> Option<usize> {
    let start = segment.find('╭')?;
    let end = segment.rfind('╰')?;
    if end < start {
        return None;
    }
    let tail = &segment[start..];
    let bottom_line_end = tail[end - start..]
        .find('\n')
        .map(|offset| end - start + offset + 1)
        .unwrap_or(tail.len());
    Some(tail[..bottom_line_end].matches('\n').count())
}

#[test]
fn guide_management_uses_environment_language_while_plain_uses_saved_language() {
    let root = tempfile::tempdir().unwrap();
    let home = root.path().canonicalize().unwrap();
    let config_dir = home.join(".copilot-shell");
    fs::create_dir(&config_dir).unwrap();
    fs::set_permissions(&config_dir, fs::Permissions::from_mode(0o700)).unwrap();
    let path = config_dir.join("config.toml");
    let saved = "[ui]\nlanguage = 'zh-CN'\n";
    fs::write(&path, saved).unwrap();
    for override_language in [
        None,
        Some("en-US"),
        Some("zh-CN"),
        Some("auto"),
        Some("invalid"),
    ] {
        for action in ["on", "off", "status", "--plain"] {
            let mut command = Command::new(env!("CARGO_BIN_EXE_cosh-shell"));
            command
                .arg0("cosh")
                .args(["guide", action])
                .env_clear()
                .env("HOME", &home)
                .env("LC_ALL", "en_US.UTF-8")
                .env("TERM", "dumb")
                .stdin(Stdio::null())
                .stdout(Stdio::piped())
                .stderr(Stdio::piped());
            if let Some(language) = override_language {
                command.env("COSH_SHELL_LANG", language);
            }
            let output = crate::support::raw_cli::wait_for_raw_cli_output(command.spawn().unwrap());
            assert!(
                output.status.success(),
                "{action}/{override_language:?}: {output:?}"
            );
            assert!(output.stderr.is_empty(), "{output:?}");
            let text = String::from_utf8(output.stdout).unwrap();
            let chinese = override_language == Some("zh-CN")
                || (action == "--plain" && matches!(override_language, None | Some("invalid")));
            let expected = match (action == "--plain", chinese) {
                (true, true) => "Cosh 配置与入门",
                (true, false) => "Cosh setup and getting started",
                (false, true) => "AI 使用提示",
                (false, false) => "AI tips",
            };
            assert!(
                text.starts_with(expected),
                "{action}/{override_language:?}: {text}"
            );
            assert_eq!(fs::read_to_string(&path).unwrap(), saved);
        }
    }
}

#[test]
fn static_guide_paths_do_not_initialize_logging() {
    for args in [vec!["guide"], vec!["guide", "--plain"]] {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("home");
        let output = Command::new(env!("CARGO_BIN_EXE_cosh-shell"))
            .arg0("cosh")
            .args(args)
            .env_clear()
            .env("HOME", &home)
            .env("TERM", "dumb")
            .env("COSH_SHELL_LANG", "en-US")
            .stdin(Stdio::null())
            .output()
            .unwrap();
        assert!(output.status.success(), "{output:?}");
        assert!(!home.exists(), "static guide created user state");
    }
}

#[test]
fn help_flag_writes_to_stdout_not_stderr() {
    // POSIX/GNU convention: --help output goes to stdout, not stderr.
    let binary = env!("CARGO_BIN_EXE_cosh-shell");
    let output = Command::new(binary)
        .arg("--help")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .expect("spawn cosh-shell --help");

    assert!(output.status.success(), "--help should exit 0");

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);

    assert!(
        stdout.contains("Usage: cosh-shell"),
        "--help text should be on stdout, got stdout={:?}",
        stdout
    );
    assert!(
        stderr.is_empty(),
        "--help should not write to stderr, got stderr={:?}",
        stderr
    );
}

#[test]
fn version_flag_writes_to_stdout_not_stderr() {
    let binary = env!("CARGO_BIN_EXE_cosh-shell");
    let output = Command::new(binary)
        .arg("--version")
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .expect("spawn cosh-shell --version");

    assert!(output.status.success(), "--version should exit 0");

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);

    assert!(
        stdout.contains("cosh-shell"),
        "--version text should be on stdout, got stdout={:?}",
        stdout
    );
    assert!(
        stderr.is_empty(),
        "--version should not write to stderr, got stderr={:?}",
        stderr
    );
}

#[test]
fn cosh_entry_version_flag_reports_the_cosh_product_version() {
    let root = tempfile::tempdir().unwrap();
    let output = Command::new(env!("CARGO_BIN_EXE_cosh-shell"))
        .arg0("cosh")
        .arg("--version")
        .env(
            "COSH_SHELL_DEFAULT_SHELL",
            root.path().join("missing-shell"),
        )
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .expect("spawn cosh --version");

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(
        output.status.success(),
        "cosh --version should exit 0, stderr={stderr:?}"
    );
    assert_eq!(stdout, format!("cosh {}\n", env!("CARGO_PKG_VERSION")));
    assert!(
        stderr.is_empty(),
        "cosh --version should not write to stderr, got {stderr:?}"
    );
}

#[test]
fn diagnostics_export_help_writes_to_stdout_not_stderr() {
    let binary = env!("CARGO_BIN_EXE_cosh-shell");
    let output = Command::new(binary)
        .args(["diagnostics", "export", "--help"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .expect("spawn cosh-shell diagnostics export --help");

    assert!(
        output.status.success(),
        "diagnostics export --help should exit 0"
    );

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);

    assert!(
        stdout.contains("Usage:"),
        "diagnostics export --help should write to stdout, got stdout={:?}",
        stdout
    );
    assert!(
        stderr.is_empty(),
        "diagnostics export --help should not write to stderr, got stderr={:?}",
        stderr
    );
}

#[test]
fn raw_cli_startup_banner_renders_when_enabled() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
    );

    assert!(output.contains("Cosh AI Shell"), "{output}");
    assert!(!output.contains("Adapter: fake"), "{output}");
    assert!(output.contains("Shell: bash"), "{output}");
    assert!(output.contains("approval: auto"), "{output}");
    assert!(!output.contains("Analysis: smart"), "{output}");
    assert!(!output.contains("Mode: auto"), "{output}");
    assert!(output.contains("/help"), "{output}");
    assert!(!output.contains("/hooks"), "{output}");
    assert!(!output.contains("/explain"), "{output}");
    assert!(
        !output.contains("┌─┐┌─┐┌─┐┬ ┬"),
        "six-line logo should not return: {output}"
    );
    assert!(
        !output.contains("Agent actions still require approval"),
        "footer should be removed: {output}"
    );
    assert!(
        !output.contains("Startup hooks: none configured"),
        "no hooks line when hooks are disabled: {output}"
    );
    assert!(!output.contains("no command ran"), "{output}");
    assert!(!output.contains("cosh-osc$ ╭ Cosh AI Shell"), "{output}");
    assert_inline_before_followup(&output, "╭ Cosh AI Shell", "exit");
    assert!(!output.contains("Thinking..."), "{output}");
}

#[test]
fn raw_cli_startup_banner_renders_cached_upgrade_notice() {
    let directory = temp_shell_home("startup-upgrade-cache");
    let cache = directory.join("upgrade-check.json");
    let executable = fs::canonicalize(env!("CARGO_BIN_EXE_cosh-shell"))
        .expect("canonical cosh-shell executable");
    let fixture = serde_json::json!({
        "version": 1,
        "checked_at": 0,
        "executable": executable,
        "method": "anolisa",
        "notice": {
            "package": "cosh-ng",
            "current": "0.1.0",
            "latest": "99.0.0",
            "command": "anolisa update cosh-ng"
        }
    });
    fs::write(
        &cache,
        serde_json::to_vec(&fixture).expect("serialize upgrade cache"),
    )
    .expect("write upgrade cache");
    let cache = cache.to_string_lossy().into_owned();
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_UPGRADE_CHECK_CACHE", &cache),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
    );

    assert!(output.contains("Update available: cosh-ng"), "{output}");
    assert!(
        output.contains(&format!("cosh-ng {} → 99.0.0", env!("CARGO_PKG_VERSION"))),
        "{output}"
    );
    assert!(!output.contains("cosh-ng 0.1.0 → 99.0.0"), "{output}");
    assert!(output.contains("anolisa update cosh-ng"), "{output}");
}

#[cfg(target_os = "linux")]
fn assert_upgrade_uses_login_path(profile_only: bool, profile_times_out: bool, ai_enabled: bool) {
    let home = temp_shell_home("upgrade-login-path");
    let bin = home.join("bin");
    fs::create_dir(&bin).expect("create upgrade bin");
    let executable = fs::canonicalize(env!("CARGO_BIN_EXE_cosh-shell")).unwrap();
    let status = serde_json::json!({"ok": true, "data": {"components": [{
        "active": true, "scope": "system", "health": [{
            "name": format!("integrity:{}", executable.display())
        }]
    }]}});
    write_executable(&bin.join("anolisa"), &format!(
        "#!/bin/sh\nprintf '%s\\n' \"$PATH\" >> \"$HOME/upgrade-path\"\ncase \"$*\" in\n'status cosh-ng --json') printf '%s\\n' '{status}';;\n'--install-mode system update cosh-ng --dry-run --json') printf '%s\\n' '{{\"ok\":true,\"data\":{{\"to_version\":\"99.0.0\",\"plan\":[\"update\"]}}}}';;\n*) exit 1;;\nesac\n"
    ));
    let delay = if profile_times_out { "6" } else { "0.2" };
    fs::write(home.join(".bash_profile"),
        format!("sleep {delay}\nprintf 'profile-hit\\n' >> \"$HOME/profile-hits\"\nexport PATH=\"$HOME/bin:$PATH\"\nPS1='upgrade-login$ '\n")
    ).unwrap();
    let inherited = if profile_only {
        "/usr/bin:/bin".to_owned()
    } else {
        format!("{}:/usr/bin:/bin", bin.display())
    };
    let ready = if profile_times_out || !ai_enabled {
        "upgrade-login$ "
    } else {
        "Update available: cosh-ng"
    };
    let input: &[u8] = if ai_enabled {
        b"exit\n"
    } else {
        b"sleep 1; exit\n"
    };
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &["--shell", "bash", "--login"],
        &[
            ("HOME", &home.display().to_string()),
            ("PATH", &inherited),
            ("COSH_SHELL_AI", if ai_enabled { "on" } else { "off" }),
            ("COSH_SHELL_ISOLATED", "0"),
            ("COSH_SHELL_LOGIN_IDENTITY", "1"),
            ("COSH_SHELL_BOOTSTRAP_PATH", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_UPGRADE_CHECK", "1"),
            (
                "COSH_SHELL_UPGRADE_CHECK_CACHE",
                &home.join("upgrade-cache.json").display().to_string(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
        ],
        &home,
        &[(ready, input)],
    );
    assert_eq!(
        fs::read_to_string(home.join("profile-hits"))
            .unwrap()
            .lines()
            .count(),
        1,
        "{output}"
    );
    if profile_times_out || !ai_enabled {
        assert!(
            !home.join("upgrade-path").exists(),
            "AI-off or unresolved startup PATH must not launch an upgrade probe: {output}"
        );
        assert!(!home.join("upgrade-cache.json").exists(), "{output}");
        fs::remove_dir_all(home).unwrap();
        return;
    }
    assert!(output.contains("Update available: cosh-ng"), "{output}");
    let paths = fs::read_to_string(home.join("upgrade-path")).expect("upgrade command PATH");
    assert_eq!(paths.lines().count(), 2, "{paths}");
    assert!(
        paths
            .lines()
            .all(|path| path.starts_with(&format!("{}:", bin.display()))),
        "{paths}"
    );
    fs::remove_dir_all(home).unwrap();
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_probe_uses_profile_only_anolisa_once() {
    assert_upgrade_uses_login_path(true, false, true);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_probe_keeps_inherited_path_control() {
    assert_upgrade_uses_login_path(false, false, true);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_probe_skips_an_unresolved_startup_path() {
    assert_upgrade_uses_login_path(false, true, true);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_probe_ai_off_blocks_profile_only_anolisa() {
    assert_upgrade_uses_login_path(true, false, false);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_probe_uses_profile_only_rpm_and_package_manager() {
    let home = temp_shell_home("upgrade-login-rpm-path");
    let bin = home.join("bin");
    fs::create_dir(&bin).unwrap();
    write_executable(&bin.join("anolisa"), "#!/bin/sh\nexit 1\n");
    write_executable(&bin.join("rpm"),
        "#!/bin/sh\nprintf 'rpm:%s\\n' \"$PATH\" >> \"$HOME/upgrade-path\"\nprintf 'cosh-ng\\n0:0.1.0-1\\n'\n");
    write_executable(&bin.join("dnf"),
        "#!/bin/sh\nprintf 'dnf:%s\\n' \"$PATH\" >> \"$HOME/upgrade-path\"\nprintf 'cosh-ng.aarch64 99.0.0-1 fixture\\n'\nexit 100\n");
    fs::write(home.join(".bash_profile"),
        "printf 'profile-hit\\n' >> \"$HOME/profile-hits\"\nexport PATH=\"$HOME/bin:$PATH\"\nPS1='upgrade-rpm$ '\n").unwrap();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &["--shell", "bash", "--login"],
        &[
            ("HOME", &home.display().to_string()),
            ("PATH", "/usr/bin:/bin"),
            ("COSH_SHELL_AI", "on"),
            ("COSH_SHELL_ISOLATED", "0"),
            ("COSH_SHELL_LOGIN_IDENTITY", "1"),
            ("COSH_SHELL_BOOTSTRAP_PATH", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_UPGRADE_CHECK", "1"),
            (
                "COSH_SHELL_UPGRADE_CHECK_CACHE",
                &home.join("upgrade-cache.json").display().to_string(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
        ],
        &home,
        &[("Update available: cosh-ng", b"exit\n")],
    );
    assert!(output.contains("sudo dnf update cosh-ng"), "{output}");
    assert_eq!(
        fs::read_to_string(home.join("profile-hits"))
            .unwrap()
            .lines()
            .count(),
        1,
        "{output}"
    );
    let paths = fs::read_to_string(home.join("upgrade-path")).unwrap();
    let expected_path = format!("{}:", bin.display());
    assert_eq!(paths.lines().count(), 2, "{paths}");
    assert!(
        paths
            .lines()
            .any(|line| line.starts_with(&format!("rpm:{expected_path}"))),
        "{paths}"
    );
    assert!(
        paths
            .lines()
            .any(|line| line.starts_with(&format!("dnf:{expected_path}"))),
        "{paths}"
    );
    fs::remove_dir_all(home).unwrap();
}

#[cfg(target_os = "linux")]
const UPGRADE_PROBE_RELEASE_MARKER: &str = "upgrade-probe-release";
#[cfg(target_os = "linux")]
const UPGRADE_PROBE_PID_FILE: &str = "upgrade-probe.pid";

#[cfg(target_os = "linux")]
fn spawn_startup_upgrade_policy_fixture(
    ai: Option<&str>,
    banner_enabled: bool,
    upgrade_enabled: bool,
    cached: bool,
) -> TerminalSession {
    let executable = fs::canonicalize(env!("CARGO_BIN_EXE_cosh-shell"))
        .expect("canonical cosh-shell executable");
    let current_evr = format!("{}-1", env!("CARGO_PKG_VERSION"));
    let cache = serde_json::json!({
        "version": 1,
        "checked_at": 0,
        "executable": executable,
        "method": "rpm",
        "notice": {
            "package": "cosh-ng",
            "current": current_evr,
            "latest": "99.0.0-1",
            "command": "sudo dnf update cosh-ng"
        }
    })
    .to_string();
    let rpm = format!(
        "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$HOME/rpm-probe.calls\"\n\
         printf 'cosh-ng\\n0:{}-1\\n'\n",
        env!("CARGO_PKG_VERSION")
    );
    let mut files = vec![
        (
            "bin/anolisa",
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$HOME/anolisa-probe.calls\"\nexit 1\n",
        ),
        ("bin/rpm", rpm.as_str()),
        (
            "bin/dnf",
            "#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$HOME/dnf-probe.calls\"\n\
             printf 'cosh-ng.x86_64 99.0.0-1 fixture\\n'\nexit 100\n",
        ),
    ];
    if cached {
        files.push(("upgrade-cache.json", cache.as_str()));
    }
    let mut envs = vec![
        ("PATH", "$HOME/bin:/usr/bin:/bin"),
        (
            "COSH_SHELL_STARTUP_BANNER",
            if banner_enabled { "1" } else { "0" },
        ),
        (
            "COSH_SHELL_UPGRADE_CHECK",
            if upgrade_enabled { "on" } else { "off" },
        ),
        ("COSH_SHELL_UPGRADE_CHECK_CACHE", "$HOME/upgrade-cache.json"),
    ];
    if let Some(ai) = ai {
        envs.push(("COSH_SHELL_AI", ai));
    }
    TerminalSession::spawn_for_shell_with_startup_env("bash", "enhanced", 200, &files, &envs)
}

#[cfg(target_os = "linux")]
fn assert_no_startup_upgrade_probe(mut session: TerminalSession) {
    session.send(b"sleep 1; printf '\\nupgrade-%s\\n' observed\n");
    session.wait_screen("startup observation window completes", |screen| {
        screen.contents().contains("\nupgrade-observed")
    });
    assert!(
        !session.home().join("anolisa-probe.calls").exists(),
        "startup launched the background ownership probe"
    );
    assert!(
        !session.home().join("dnf-probe.calls").exists(),
        "startup launched a package upgrade check"
    );
    session.finish();
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_startup_upgrade_policy_ai_off_blocks_probe() {
    assert_no_startup_upgrade_probe(spawn_startup_upgrade_policy_fixture(
        Some("off"),
        true,
        true,
        false,
    ));
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_startup_upgrade_policy_ai_off_preserves_cache_and_rpm_lookup() {
    let mut session = spawn_startup_upgrade_policy_fixture(Some("off"), true, true, true);
    session.wait_screen("cached upgrade notice and command are rendered", |screen| {
        let contents = screen.contents();
        contents.contains("Update available: cosh-ng")
            && contents.contains("sudo dnf update cosh-ng")
    });
    let contents = session.screen().contents();
    assert!(contents.contains("Update available: cosh-ng"), "{contents}");
    assert!(contents.contains("sudo dnf update cosh-ng"), "{contents}");
    assert!(
        session.home().join("rpm-probe.calls").exists(),
        "cached RPM notice must retain its local ownership lookup"
    );
    assert_no_startup_upgrade_probe(session);
}

#[cfg(target_os = "linux")]
fn assert_startup_upgrade_probe_runs(ai: Option<&str>) {
    let mut session = spawn_startup_upgrade_policy_fixture(ai, true, true, false);
    session.wait_screen("AI-enabled startup completes its package probe", |screen| {
        screen.contents().contains("Update available: cosh-ng")
    });
    let calls = fs::read_to_string(session.home().join("dnf-probe.calls"))
        .expect("AI-enabled startup executes fixture dnf");
    assert_eq!(calls.trim(), "check-update cosh-ng");
    session.finish();
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_startup_upgrade_policy_ai_on_executes_probe() {
    assert_startup_upgrade_probe_runs(Some("on"));
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_startup_upgrade_policy_default_ai_executes_probe() {
    assert_startup_upgrade_probe_runs(None);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_startup_upgrade_policy_upgrade_optout_blocks_probe() {
    assert_no_startup_upgrade_probe(spawn_startup_upgrade_policy_fixture(
        Some("on"),
        true,
        false,
        false,
    ));
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_startup_upgrade_policy_banner_optout_blocks_probe() {
    assert_no_startup_upgrade_probe(spawn_startup_upgrade_policy_fixture(
        Some("on"),
        false,
        true,
        false,
    ));
}

/// Spawns bash with a fake system-scope anolisa whose status probe records its PID in
/// `UPGRADE_PROBE_PID_FILE` and blocks until the test writes `UPGRADE_PROBE_RELEASE_MARKER`,
/// so the first login has no cache and the probe result lands after the banner.
#[cfg(target_os = "linux")]
fn spawn_with_gated_upgrade_probe() -> TerminalSession {
    spawn_with_gated_upgrade_probe_inputrc(None)
}

#[cfg(target_os = "linux")]
fn spawn_with_gated_upgrade_probe_inputrc(inputrc: Option<&str>) -> TerminalSession {
    let files: Vec<_> = inputrc
        .map(|inputrc| ("inputrc", inputrc))
        .into_iter()
        .collect();
    spawn_with_gated_upgrade_probe_for_shell("bash", &files)
}

#[cfg(target_os = "linux")]
fn spawn_with_gated_upgrade_probe_for_shell(
    shell: &str,
    extra_files: &[(&str, &str)],
) -> TerminalSession {
    let executable = fs::canonicalize(env!("CARGO_BIN_EXE_cosh-shell"))
        .expect("canonical cosh-shell executable");
    let marker = UPGRADE_PROBE_RELEASE_MARKER;
    let pid_file = UPGRADE_PROBE_PID_FILE;
    let status = serde_json::json!({
        "ok": true,
        "data": {
            "components": [{
                "active": true,
                "scope": "system",
                "health": [{ "name": format!("integrity:{}", executable.display()) }]
            }]
        }
    });
    let update = serde_json::json!({
        "ok": true,
        "data": {
            "package": "cosh-ng",
            "to_version": "99.0.0",
            "plan": ["update cosh-ng"]
        }
    });
    // A system record probed from a non-root session only succeeds with an explicit scope;
    // the default user-mode update is rejected like anolisa rejects read-only system records.
    let anolisa = format!(
        "#!/bin/sh\ncase \"$*\" in\n  'status cosh-ng --json')\n    printf '%s\\n' \"$$\" > \"$HOME/{pid_file}\"\n    while [ ! -f \"$HOME/{marker}\" ]; do sleep 0.01; done\n    printf '%s\\n' '{status}'\n    ;;\n  '--install-mode system update cosh-ng --dry-run --json')\n    printf '%s\\n' '{update}'\n    ;;\n  *)\n    exit 1\n    ;;\nesac\n"
    );
    let path = "$HOME/bin:/usr/bin:/bin";
    let mut files = vec![("bin/anolisa", anolisa.as_str())];
    files.extend_from_slice(extra_files);
    // Wide enough that the notice panel keeps the scoped command on one row.
    let mut session = TerminalSession::spawn_for_shell_with_startup_env(
        shell,
        "enhanced",
        200,
        &files,
        &[
            ("PATH", path),
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_UPGRADE_CHECK_CACHE", "$HOME/upgrade-cache.json"),
        ],
    );
    session.wait_screen(
        "startup banner before releasing the upgrade probe",
        |screen| {
            let contents = screen.contents();
            contents.contains("Cosh AI Shell") && contents.contains("Help: /help")
        },
    );
    session
}

#[cfg(target_os = "linux")]
fn release_upgrade_probe(session: &TerminalSession) {
    fs::write(
        session.home().join(UPGRADE_PROBE_RELEASE_MARKER),
        "release probe",
    )
    .expect("release upgrade probe");
    let deadline = Instant::now() + Duration::from_secs(5);
    while !session.home().join("upgrade-cache.json").exists() {
        assert!(
            Instant::now() < deadline,
            "upgrade probe result was not delivered"
        );
        thread::sleep(Duration::from_millis(10));
    }
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_renders_at_an_idle_prompt_without_input() {
    let mut session = spawn_with_gated_upgrade_probe();
    session.wait_screen("startup banner before upgrade probe completes", |screen| {
        let contents = screen.contents();
        contents.contains("╭ Cosh AI Shell") && !contents.contains("Update available: cosh-ng")
    });
    release_upgrade_probe(&session);

    session.wait_screen("idle prompt renders deferred upgrade notice", |screen| {
        let contents = screen.contents();
        contents.contains("Update available: cosh-ng")
            && contents.contains("sudo anolisa --install-mode system update cosh-ng")
    });
    session.finish();
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_skips_the_session_after_typed_input() {
    let mut session = spawn_with_gated_upgrade_probe();

    let draft = "echo draft-preserved";
    session.send(draft.as_bytes());
    session.wait_screen("draft before upgrade probe completes", |screen| {
        screen.contents().contains(draft)
    });
    release_upgrade_probe(&session);

    session.send(b"\x01");
    session.wait_screen("completed probe preserves active draft", |screen| {
        let contents = screen.contents();
        contents.contains(draft) && !contents.contains("Update available: cosh-ng")
    });

    // Typed keys are zero-count writes that may hide a custom accept-line
    // binding, so submitting the draft leaves the prompt occupied for good.
    session.send(b"\n");
    session.wait_screen("typed draft runs", |screen| {
        screen.contents().contains("\ndraft-preserved")
    });
    assert_upgrade_notice_skipped_for_the_session(&mut session);
    session.finish_with_input(b"exit 0\n", 0);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_waits_until_the_next_prompt_after_a_failed_command() {
    let mut session = spawn_with_gated_upgrade_probe();

    // One write carries the whole line, so its submit is counted and the
    // prompt after the failure is a `CommandFailed` boundary.
    session.send(
        b"printf 'upgrade-command-%s\\n' started; sleep 1; printf 'failed-%s\\n' command; false\n",
    );
    session.wait_screen(
        "command starts before completing the upgrade probe",
        |screen| screen.contents().contains("\nupgrade-command-started"),
    );
    release_upgrade_probe(&session);

    session.wait_screen("next prompt renders deferred upgrade notice", |screen| {
        let contents = screen.contents();
        contents.contains("Update available: cosh-ng")
            && contents.contains("sudo anolisa --install-mode system update cosh-ng")
    });
    let contents = session.screen().contents();
    let command_output = contents
        .rfind("failed-command")
        .expect("failed command output");
    let notice = contents
        .rfind("Update available: cosh-ng")
        .expect("deferred upgrade notice");
    assert!(
        command_output < notice,
        "upgrade notice rendered before the failed command completed:\n{contents}"
    );
    session.finish_with_input(b"exit 0\n", 0);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_preserves_input_after_a_completed_command() {
    let mut session = spawn_with_gated_upgrade_probe();

    session.send(b"printf 'first-command-done\\n'\n");
    session.wait_screen("first command reaches its next prompt", |screen| {
        let contents = screen.contents();
        contents.contains("first-command-done") && contents.trim_end().ends_with("screen$")
    });

    let draft = "echo second-command-draft";
    session.send(draft.as_bytes());
    session.wait_screen("second command draft", |screen| {
        screen.contents().contains(draft)
    });
    let prompt_column = session.prompt().len() as u16;
    session.send(b"\x01");
    session.wait_screen("second draft reports input empty", |screen| {
        screen.contents().contains(draft) && screen.cursor_position().1 == prompt_column
    });

    release_upgrade_probe(&session);
    thread::sleep(Duration::from_millis(1500));

    // Force the fixture to drain output produced by the idle poll. Before the
    // prompt barrier fix, that poll inserted the notice into this active draft.
    session.send(b"\x05");
    session.wait_screen("completed probe preserves the second draft", |screen| {
        let contents = screen.contents();
        contents.contains(draft) && !contents.contains("Update available: cosh-ng")
    });

    // The typed draft is zero-count input, so its submission keeps the prompt
    // occupied for the rest of the login.
    session.send(b"\n");
    session.wait_screen("second command runs", |screen| {
        screen.contents().contains("\nsecond-command-draft")
    });
    assert_upgrade_notice_skipped_for_the_session(&mut session);
    session.finish_with_input(b"exit 0\n", 0);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_skips_the_session_after_custom_accept_line_typeahead() {
    // `C-x` is also a Readline key-sequence prefix, so the binding fires only
    // after `keyseq-timeout` while the PTY stays silent; no quiet window can
    // tell that C is still queued.
    let inputrc = "set editing-mode emacs\nset enable-bracketed-paste on\n\"\\C-x\": accept-line\n";
    let mut session = spawn_with_gated_upgrade_probe_inputrc(Some(inputrc));

    session.send(b"printf 'A-%s\\n' started; sleep 2; printf 'A-%s\\n' done\n");
    session.wait_screen("first command is still running", |screen| {
        screen.contents().contains("A-started")
    });

    session.send(b"sleep 1; printf 'B-%s\\n' done\x18");
    session.send(b"sleep 1; printf 'C-%s\\n' done\x18");
    release_upgrade_probe(&session);

    session.wait_screen("consecutive custom accept-line typeahead runs", |screen| {
        screen.contents().contains("C-done")
    });
    assert_upgrade_notice_skipped_for_the_session(&mut session);
    session.finish_with_input(b"exit 0\n", 0);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_skips_the_zsh_session_after_typed_input() {
    // Ordinary zsh keystrokes typed before Enter are zero-count writes, which
    // byte counting cannot tell apart from a custom accept-line widget.
    if Command::new("zsh").arg("--version").output().is_err() {
        return;
    }
    let mut session = spawn_with_gated_upgrade_probe_for_shell("zsh", &[]);
    session.wait_screen("startup banner before upgrade probe completes", |screen| {
        screen.contents().contains("╭ Cosh AI Shell")
    });

    // Wait for the echo so the leading keystrokes cannot coalesce with the
    // submit into one counted write; the relay must see a zero-count write.
    session.send(b"echo ");
    session.wait_screen("leading zsh keystrokes echo", |screen| {
        screen.contents().contains("screen$ echo")
    });
    session.send(b"first-zsh-done\n");
    session.wait_screen("first zsh command completes", |screen| {
        screen.contents().contains("\nfirst-zsh-done")
    });

    release_upgrade_probe(&session);
    assert_upgrade_notice_skipped_for_the_session(&mut session);
    session.finish_with_input(b"exit 0\n", 0);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_skips_the_session_after_zsh_bindkey_typeahead() {
    // ZLE `bindkey` submissions are as invisible to byte counting as Readline
    // `bind` ones. `^T` is no ZLE prefix, so every queued command runs.
    if Command::new("zsh").arg("--version").output().is_err() {
        return;
    }
    let zshrc = "PROMPT='screen$ '\nRPROMPT=''\nbindkey -e\nbindkey '^T' accept-line\n";
    let mut session = spawn_with_gated_upgrade_probe_for_shell("zsh", &[(".zshrc", zshrc)]);

    session.send(b"printf 'A-%s\\n' started; sleep 2; printf 'A-%s\\n' done\n");
    session.wait_screen("first zsh command is still running", |screen| {
        screen.contents().contains("A-started")
    });

    session.send(b"sleep 1; printf 'B-%s\\n' done\x14");
    session.send(b"sleep 1; printf 'C-%s\\n' done\x14");
    release_upgrade_probe(&session);

    session.wait_screen("consecutive zsh bindkey typeahead runs", |screen| {
        screen.contents().contains("C-done")
    });
    assert_upgrade_notice_skipped_for_the_session(&mut session);
    session.finish_with_input(b"exit 0\n", 0);
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_upgrade_notice_waits_for_a_queued_typeahead_command() {
    let mut session = spawn_with_gated_upgrade_probe();

    session.send(b"printf 'A-%s\\n' started; sleep 2; printf 'A-%s\\n' done\n");
    session.wait_screen("first command is still running", |screen| {
        screen.contents().contains("A-started")
    });

    session.send(b"sleep 1; printf 'B-%s\\n' done\n");
    release_upgrade_probe(&session);

    session.wait_screen("notice follows the queued typeahead command", |screen| {
        let contents = screen.contents();
        contents.contains("B-done") && contents.contains("Update available: cosh-ng")
    });
    let contents = session.screen().contents();
    let command_output = contents
        .rfind("B-done")
        .expect("queued typeahead command output");
    let notice = contents
        .rfind("Update available: cosh-ng")
        .expect("deferred upgrade notice");
    assert!(
        command_output < notice,
        "upgrade notice rendered before queued typeahead completed:\n{contents}"
    );

    session.finish_with_input(b"exit 0\n", 0);
}

/// Asserts that held prompt occupancy skips the deferred notice for the rest
/// of the login: neither an idle prompt that outlasts any default line-editor
/// key timeout nor the prompt boundaries of later counted submissions may
/// render it.
#[cfg(target_os = "linux")]
fn assert_upgrade_notice_skipped_for_the_session(session: &mut TerminalSession) {
    thread::sleep(Duration::from_millis(1500));
    session.send(b"printf 'after-%s\\n' idle\n");
    session.wait_screen("counted submission after the idle prompt", |screen| {
        screen.contents().contains("\nafter-idle")
    });
    // A second command drains anything the first boundary rendered late.
    session.send(b"printf 'final-%s\\n' check\n");
    session.wait_screen("second counted submission", |screen| {
        screen.contents().contains("\nfinal-check")
    });
    // Raw output also covers a notice that already scrolled off the screen.
    let output = session.raw_output();
    assert!(
        !output.contains("Update available: cosh-ng"),
        "deferred upgrade notice rendered after zero-count input:\n{output}"
    );
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_exit_kills_an_in_flight_upgrade_probe() {
    let session = spawn_with_gated_upgrade_probe();
    let pid_file = session.home().join(UPGRADE_PROBE_PID_FILE);
    let deadline = Instant::now() + Duration::from_secs(5);
    let probe = loop {
        let pid = fs::read_to_string(&pid_file).ok();
        if let Some(pid) = pid.and_then(|pid| pid.trim().parse::<u32>().ok()) {
            break pid;
        }
        assert!(Instant::now() < deadline, "upgrade probe did not start");
        thread::sleep(Duration::from_millis(10));
    };

    // The probe is still blocked on the release marker, so only shell shutdown can stop it.
    session.finish();
    let deadline = Instant::now() + Duration::from_secs(5);
    let process = std::path::PathBuf::from(format!("/proc/{probe}"));
    while process.exists() {
        assert!(
            Instant::now() < deadline,
            "upgrade probe {probe} was not reaped after shell exit"
        );
        thread::sleep(Duration::from_millis(10));
    }
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_rpm_cache_check_does_not_hold_the_first_prompt_after_rpm_exits() {
    assert_rpm_cache_check_releases_first_prompt("true");
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_rpm_cache_check_does_not_hold_the_first_prompt_after_rpm_times_out() {
    assert_rpm_cache_check_releases_first_prompt("exec sleep 30");
}

/// Seeds an RPM-method cache so startup revalidates it with a fake `rpm` whose first call
/// leaves a descendant in its own session holding the pipes, then runs `first_call_tail`.
#[cfg(target_os = "linux")]
fn assert_rpm_cache_check_releases_first_prompt(first_call_tail: &str) {
    let executable = fs::canonicalize(env!("CARGO_BIN_EXE_cosh-shell"))
        .expect("canonical cosh-shell executable");
    let cache = serde_json::json!({
        "version": 1,
        "checked_at": 0,
        "executable": executable,
        "method": "rpm",
        "notice": {
            "package": "cosh-ng",
            "current": "1.0.0-1",
            "latest": "99.0.0-1",
            "command": "sudo dnf update cosh-ng"
        }
    })
    .to_string();
    let rpm = format!(
        "#!/bin/sh\nif mkdir \"$HOME/rpm-first-probe\" 2>/dev/null; then\n  \
         setsid sh -c 'echo $$ > \"$0\"; exec sleep 30' \"$HOME/escaped.pid\" &\n  \
         while [ ! -s \"$HOME/escaped.pid\" ]; do sleep 0.01; done\n  {first_call_tail}\nfi\n\
         printf 'cosh-ng\\n1.0.0-1\\n'\n"
    );
    let started = Instant::now();
    let session = TerminalSession::spawn_for_shell_with_startup_env(
        "bash",
        "enhanced",
        100,
        &[("bin/rpm", &rpm), ("upgrade-cache.json", &cache)],
        &[
            ("PATH", "$HOME/bin:/usr/bin:/bin"),
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_UPGRADE_CHECK_CACHE", "$HOME/upgrade-cache.json"),
        ],
    );
    let elapsed = started.elapsed();
    let pid = fs::read_to_string(session.home().join("escaped.pid")).unwrap_or_default();
    if let Ok(pid) = pid.trim().parse::<i32>() {
        let _ = nix::sys::signal::killpg(
            nix::unistd::Pid::from_raw(pid),
            nix::sys::signal::Signal::SIGKILL,
        );
    }
    session.finish();

    assert!(
        !pid.is_empty(),
        "fake rpm was not consulted for the RPM cache"
    );
    assert!(
        elapsed < Duration::from_secs(5),
        "first prompt waited {elapsed:?}"
    );
}

#[test]
fn raw_cli_startup_banner_uses_zh_language_env() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_LANG", "zh-CN"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("Cosh AI Shell"), "{output}");
    assert!(!output.contains("后端: fake"), "{output}");
    assert!(output.contains("Shell: bash"), "{output}");
    assert!(output.contains("审批: auto"), "{output}");
    assert!(!output.contains("分析: smart"), "{output}");
    assert!(!output.contains("模式: auto"), "{output}");
    assert!(output.contains("/help"), "{output}");
}

#[test]
fn raw_cli_startup_banner_reports_effective_modes() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_APPROVAL_MODE", "trust"),
            ("COSH_SHELL_ANALYSIS_MODE", "manual"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("approval: trust"), "{output}");
    assert!(!output.contains("Analysis: manual"), "{output}");
}

#[test]
fn raw_cli_startup_approval_alias_and_invalid_value_fail_closed() {
    for value in ["balanced", "invalid"] {
        let output = run_raw_cli_with_env(
            "fake",
            "exit\n",
            &[
                ("COSH_SHELL_STARTUP_BANNER", "1"),
                ("COSH_SHELL_APPROVAL_MODE", value),
                ("TERM", "xterm-256color"),
            ],
        );

        assert!(output.contains("approval: recommend"), "{value}: {output}");
        assert!(!output.contains("approval: auto"), "{value}: {output}");
    }
}

#[test]
fn raw_cli_plain_startup_banner_keeps_both_modes() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_RENDER", "plain"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("approval: auto"), "{output}");
    assert!(!output.contains("Analysis: smart"), "{output}");
}

fn private_startup_health_home(label: &str) -> std::path::PathBuf {
    let home = temp_shell_home(label);
    fs::set_permissions(&home, fs::Permissions::from_mode(0o700)).unwrap();
    home
}

#[test]
fn raw_cli_startup_health_fixture_renders_when_enabled() {
    let cwd = private_startup_health_home("startup-health-fixture");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        &[("Ask directly", b"exit\n")],
    );

    assert!(output.contains("Health check"), "{output}");
    assert!(output.contains("warning"), "{output}");
    assert!(output.contains("Load  1m"), "{output}");
    assert!(!output.contains("Load  Load 1m"), "{output}");
    assert!(output.contains("Memory  used"), "{output}");
    assert!(!output.contains("Mem avail 94%"), "{output}");
    assert!(output.contains("Swap used"), "{output}");
    assert!(output.contains("Needs attention"), "{output}");
    assert!(output.contains("Ask directly"), "{output}");
    assert!(first_health_prompt(&output).is_some(), "{output}");
    assert_eq!(output.matches("Ask directly").count(), 1, "{output}");
    assert!(!output.contains("Next:"), "{output}");
    assert_inline_before_followup(&output, "╭─ Health check", "exit");
}

#[test]
fn raw_cli_startup_health_disabled_renders_no_row() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "disabled"),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("/help"), "{output}");
    assert!(!output.contains("Health: ok"), "{output}");
    assert!(!output.contains("Health check"), "{output}");
}

#[test]
fn raw_cli_startup_health_matches_welcome_and_configured_content_width() {
    let cwd = private_startup_health_home("startup-health-card-width");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("COSH_SHELL_WIDTH", "140"),
            ("TERM", "xterm-256color"),
        ],
        &cwd,
        vec![
            (b"?? hello\n".to_vec(), Duration::from_millis(1600)),
            (b"exit\n".to_vec(), Duration::from_millis(900)),
        ],
    );

    assert!(output.contains("Cosh AI Shell"), "{output}");
    assert!(output.contains("Health check"), "{output}");
    assert!(output.contains("Received shell prompt request"), "{output}");
    let widths = box_line_widths(&output);
    assert!(
        widths.len() >= 3,
        "expected startup, health and agent boxes\n{output}"
    );
    assert!(
        widths.iter().all(|width| *width == 140),
        "welcome, health and Agent use configured width: {widths:?}\n{output}"
    );
}

#[cfg(target_os = "linux")]
#[test]
fn review_regression_startup_fits_actual_narrow_pty_with_or_without_width_override() {
    for width in [None, Some("140")] {
        let mut environment = vec![
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_LANG", "en-US"),
        ];
        if let Some(width) = width {
            environment.push(("COSH_SHELL_WIDTH", width));
        }
        let mut session =
            TerminalSession::spawn_for_shell_with_env("bash", "enhanced", 32, &environment);
        session.wait_screen("narrow startup banner is rendered", |screen| {
            let contents = screen.contents();
            contents.contains("Cosh AI Shell") && contents.contains("Help: /help")
        });
        let plain = strip_ansi_escape(&session.raw_output());
        assert!(plain.contains("Cosh AI Shell"), "{plain}");
        assert!(plain.contains("/help"), "{plain}");
        assert!(!plain.contains('╭'), "{plain}");
        let welcome = plain.split("Cosh AI Shell").nth(1).unwrap();
        let welcome = welcome.split("Help: /help").next().unwrap();
        for line in welcome.lines() {
            assert!(
                terminal_display_width(line.trim_end_matches('\r')) <= 32,
                "{line:?}"
            );
        }
        session.finish();
    }
}

#[test]
fn raw_cli_startup_health_critical_fixture_uses_compact_oom_copy() {
    let cwd = private_startup_health_home("startup-health-critical-fixture");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-critical"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        &[("Ask directly", b"exit\n")],
    );

    assert!(output.contains("Health check"), "{output}");
    assert!(output.contains("critical"), "{output}");
    assert!(output.contains("OOM"), "{output}");
    assert!(output.contains("Ask directly"), "{output}");
    assert!(
        output.contains("Help me check the recent OOM impact on java")
            && output.contains("and its memory limits"),
        "{output}"
    );
    assert!(!output.contains("CONSTRAINT_"), "{output}");
    assert!(!output.contains("current pressure"), "{output}");
    assert!(!output.contains("OOM age"), "{output}");
    assert!(!output.contains("process python"), "{output}");
    assert!(!output.contains("pid "), "{output}");
    assert!(!output.contains("constraint "), "{output}");
    assert!(!output.contains("Next:"), "{output}");
    assert!(!output.contains("██████████"), "{output}");
}

#[test]
fn raw_cli_startup_health_degraded_fixture_is_read_only() {
    let cwd = private_startup_health_home("startup-health-degraded-read-only");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-degraded"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        vec![
            (b"\t\n".to_vec(), Duration::from_millis(1400)),
            (b"exit\n".to_vec(), Duration::from_millis(700)),
        ],
    );

    assert!(output.contains("Health check"), "{output}");
    assert!(output.contains("degraded"), "{output}");
    assert!(output.contains("Ask directly"), "{output}");
    assert!(first_health_prompt(&output).is_some(), "{output}");
    assert!(!output.contains("[Personal]"), "{output}");
    assert!(!output.contains("Tab insert"), "{output}");
    assert!(!output.contains("Enter ask"), "{output}");
    assert!(!output.contains("Shift+Tab cycle"), "{output}");
    assert!(
        !output.contains("Received shell prompt request:"),
        "{output}"
    );
}

#[test]
fn raw_cli_startup_health_healthy_fixture_renders_resource_summary_once() {
    let cwd = private_startup_health_home("startup-health-healthy-fixture");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-healthy"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
        ],
        &cwd,
        vec![(b"exit\n".to_vec(), Duration::from_millis(150))],
    );

    let visible = compact_without_box_chars(&output);
    assert!(visible.contains("Cosh AI Shell"), "{output}");
    assert!(
        visible.contains("Health check: no anomalies in checked items"),
        "{output}"
    );
    // The deferred path must not render the resource summary again.
    assert_eq!(visible.matches("Health check:").count(), 1, "{output}");
    for resource in [
        "1m 0.8 / 4 cores (0.2x)",
        "Memory used 51%",
        "15.6 GiB available / 32.0 GiB",
        "Disk / used 42%",
        "100.0 GiB available",
    ] {
        assert!(visible.contains(resource), "missing {resource}: {output}");
    }
    assert!(!visible.contains("Unavailable:"), "{output}");
    assert!(!visible.contains("Needs attention"), "{output}");
    assert!(!output.contains("Ask directly"), "{output}");
    assert_inline_before_followup(&output, "╭ Cosh AI Shell", "exit");
    assert_inline_before_followup(
        &output,
        "Health check: no anomalies in checked items",
        "exit",
    );
}

#[test]
fn raw_cli_startup_health_no_color_keeps_readable_content() {
    let cwd = private_startup_health_home("startup-health-no-color");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("NO_COLOR", "1"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        &[("Ask directly", b"exit\n")],
    );

    assert!(output.contains("Health check"), "{output}");
    assert!(output.contains("warning"), "{output}");
    assert!(output.contains("Load  1m"), "{output}");
    assert!(!output.contains("Load  Load 1m"), "{output}");
    assert!(output.contains("Memory  used"), "{output}");
    assert!(!output.contains("Mem avail 94%"), "{output}");
    assert!(output.contains("Ask directly"), "{output}");
    assert!(first_health_prompt(&output).is_some(), "{output}");
    assert!(!output.contains("Next:"), "{output}");
    let health_block = output
        .split("Health check")
        .nth(1)
        .unwrap_or(output.as_str())
        .split("Ask directly")
        .next()
        .unwrap_or(output.as_str());
    assert!(!health_block.contains("\x1b["), "{output}");
}

#[test]
fn raw_cli_startup_health_dumb_terminal_uses_plain_fallback() {
    let cwd = private_startup_health_home("startup-health-dumb");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "dumb"),
        ],
        &cwd,
        &[("Memory  used", b"exit\n")],
    );

    assert!(output.contains("Health check:"), "{output}");
    assert!(output.contains("warning"), "{output}");
    assert!(output.contains("Load  1m"), "{output}");
    assert!(!output.contains("Load  Load 1m"), "{output}");
    assert!(output.contains("Memory  used"), "{output}");
    assert!(!output.contains("Mem avail 94%"), "{output}");
    assert!(!output.contains("Ask directly"), "{output}");
    assert!(!output.contains("Shift+Tab cycle"), "{output}");
    assert!(!output.contains("▕"), "{output}");
    assert!(!output.contains("Next:"), "{output}");
    assert!(!output.contains('╭'), "{output}");
    assert!(!output.contains('│'), "{output}");
    assert!(!output.contains('╰'), "{output}");
}

#[test]
fn raw_cli_startup_health_suppresses_only_the_visible_primary_try_item() {
    let cwd = private_startup_health_home("startup-health-suppressed-try");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let home = cwd.to_string_lossy().into_owned();
    let env = [
        ("COSH_SHELL_STARTUP_BANNER", "1"),
        ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
        ("HOME", home.as_str()),
        (
            "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
            suppression_store.as_str(),
        ),
        ("COSH_SHELL_LANG", "en-US"),
        ("TERM", "xterm-256color"),
        ("COSH_SHELL_ISOLATED", "0"),
    ];

    let first = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &env,
        &cwd,
        &[("Ask directly", b"exit\n")],
    );
    assert!(first.contains("Ask directly"), "{first}");
    assert!(!first.contains("Next:"), "{first}");

    let second = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &env,
        &cwd,
        &[("Health check", b"exit\n")],
    );
    assert!(second.contains("Health check"), "{second}");
    assert!(second.contains("warning"), "{second}");
    let first_prompt = first_health_prompt(&first).expect("first primary health prompt");
    assert!(!second.contains(&first_prompt), "{second}");
    assert!(
        !second.contains("Ask directly"),
        "displayed candidates are charged once: {second}"
    );
    assert!(!second.contains("Next:"), "{second}");
}

#[test]
fn raw_cli_startup_health_banner_disabled_does_not_suppress_later_prompt() {
    let cwd = private_startup_health_home("startup-health-hidden-no-suppress");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store_str = suppression_store.to_string_lossy().into_owned();

    let hidden = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "0"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store_str.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        vec![(b"exit\n".to_vec(), Duration::from_millis(150))],
    );
    assert!(!hidden.contains("Health check"), "{hidden}");
    assert!(
        !suppression_store.exists(),
        "hidden health scan should not persist suppression"
    );

    let shown = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store_str.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        &[("Ask directly", b"exit\n")],
    );

    assert!(shown.contains("Health check"), "{shown}");
    assert!(shown.contains("Ask directly"), "{shown}");
}

#[test]
fn raw_cli_startup_health_prompt_ghost_tab_fills_first_suggestion() {
    let cwd = private_startup_health_home("startup-health-ghost-tab");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("NO_COLOR", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_RENDER", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        &[
            (" › Help me check memory pressure, top consumers", b"\t\n"),
            ("Received shell prompt request", b"exit\n"),
        ],
    );

    assert!(output.contains("Ask directly"), "{output}");
    assert!(
        output.contains("Help me check memory pressure, top consumers"),
        "{output}"
    );
    let first_prompt = first_health_prompt(&output).expect("first health prompt");
    let compact = compact_without_box_chars(&output);
    assert!(
        compact.contains(&format!("Received shell prompt request: {first_prompt}")),
        "{output}"
    );
    assert!(
        compact.contains("Runtime context hints visible to Agent"),
        "{output}"
    );
    assert!(compact.contains("health_scan"), "{output}");
    assert!(compact.contains("scan_id=health-"), "{output}");
    assert!(compact.contains("bounded_facts_only=true"), "{output}");
    assert!(
        !output.contains("command not found: Check current memory pressure"),
        "{output}"
    );
}

#[test]
fn raw_cli_startup_health_prompt_ghost_tab_only_does_not_submit() {
    let cwd = private_startup_health_home("startup-health-ghost-tab-only");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("NO_COLOR", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_RENDER", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        vec![
            (b"\t".to_vec(), Duration::from_millis(1400)),
            (vec![0x15], Duration::from_millis(300)),
            (b"exit\n".to_vec(), Duration::from_millis(700)),
        ],
    );

    assert!(first_health_prompt(&output).is_some(), "{output}");
    assert!(
        !output.contains("Received shell prompt request:"),
        "{output}"
    );
}

#[test]
fn raw_cli_startup_health_shift_tab_cycles_then_enter_submits_active_prompt() {
    let cwd = private_startup_health_home("startup-health-shift-tab-enter");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        &[
            (" › Help me check memory pressure, top consumers", b"\x1b[Z"),
            ("Help me check swap pressure and available memory", b"\n"),
            (
                "Received shell prompt request: Help me check swap pressure",
                b"exit\n",
            ),
        ],
    );

    assert_eq!(output.matches("Ask directly").count(), 1, "{output}");
    assert!(
        output.contains("\x1b[2m › ")
            && output.contains("Help me check swap pressure and available memory"),
        "{output}"
    );
    assert!(
        compact_without_box_chars(&output).contains(
            "Received shell prompt request: Help me check swap pressure and available memory"
        ),
        "{output}"
    );
    assert!(!output.contains("command not found"), "{output}");
}

#[test]
fn raw_cli_startup_health_prompt_selection_respects_terminal_capability_not_color() {
    for (name, extra_env) in [
        ("dumb", vec![("TERM", "dumb")]),
        (
            "plain",
            vec![("TERM", "xterm-256color"), ("COSH_SHELL_RENDER", "plain")],
        ),
        (
            "no-color",
            vec![("TERM", "xterm-256color"), ("NO_COLOR", "1")],
        ),
    ] {
        let cwd = private_startup_health_home(&format!("startup-health-ghost-disabled-{name}"));
        // Terminal capability is independent of disk sync latency within the claim deadline.
        #[cfg(target_os = "linux")]
        let suppression_home = tempfile::tempdir_in("/dev/shm").unwrap();
        #[cfg(not(target_os = "linux"))]
        let suppression_home = tempfile::tempdir().unwrap();
        fs::set_permissions(suppression_home.path(), fs::Permissions::from_mode(0o700)).unwrap();
        let suppression_store = suppression_home.path().join("health-suppression");
        let suppression_store = suppression_store.to_string_lossy().into_owned();
        let mut env = vec![
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("COSH_SHELL_ISOLATED", "0"),
        ];
        env.extend(extra_env);
        let steps: &[(&str, &[u8])] = if name == "dumb" {
            &[("Health check:", b"\t\nexit\n")]
        } else {
            &[
                (" › Help me check memory pressure, top consumers", b"\t\n"),
                ("Received shell prompt request:", b"exit\n"),
            ]
        };
        let output =
            run_raw_cli_with_args_env_current_dir_and_marker_input("fake", &[], &env, &cwd, steps);

        if name == "dumb" {
            assert!(!output.contains("Ask directly"), "{name}\n{output}");
            assert!(first_health_prompt(&output).is_none(), "{name}\n{output}");
            assert!(
                !output.contains("Received shell prompt request:"),
                "{name}\n{output}"
            );
        } else {
            assert!(output.contains("Ask directly"), "{name}\n{output}");
            assert!(first_health_prompt(&output).is_some(), "{name}\n{output}");
            assert!(
                output.contains("Received shell prompt request:"),
                "{name}\n{output}"
            );
        }
    }
}

#[test]
fn raw_cli_startup_health_prompt_ghost_does_not_override_manual_input() {
    let cwd = private_startup_health_home("startup-health-ghost-manual");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("NO_COLOR", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_RENDER", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_ISOLATED", "0"),
        ],
        &cwd,
        vec![
            (b"echo manual\n".to_vec(), Duration::from_millis(1400)),
            (b"exit\n".to_vec(), Duration::from_millis(700)),
        ],
    );

    assert!(first_health_prompt(&output).is_some(), "{output}");
    assert!(output.contains("echo manual"), "{output}");
    assert!(output.contains("manual"), "{output}");
    assert!(
        !output.contains("Received shell prompt request: Check current memory pressure"),
        "{output}"
    );
    assert!(
        !output.contains("command not found: Check current memory pressure"),
        "{output}"
    );
}

#[test]
fn raw_cli_startup_health_context_is_not_attached_to_plain_agent_request() {
    let cwd = private_startup_health_home("startup-health-context");
    let suppression_store = cwd.join("health-suppression");
    let suppression_store = suppression_store.to_string_lossy().into_owned();
    let output = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
            (
                "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                suppression_store.as_str(),
            ),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
        ],
        &cwd,
        vec![
            (
                b"please show context\n".to_vec(),
                Duration::from_millis(1_000),
            ),
            (b"exit\n".to_vec(), Duration::from_millis(100)),
        ],
    );

    assert!(output.contains("Health check"), "{output}");
    assert!(
        output.contains("Runtime context hints visible to Agent"),
        "{output}"
    );
    let compact = compact_terminal_words(&output);
    assert!(compact.contains("Runtime context hints visible to Agent: <none>"));
    assert!(!compact.contains("health_scan"), "{output}");
    assert!(!compact.contains("scan_id=health-"), "{output}");
    assert!(!compact.contains("bounded_facts_only=true"), "{output}");
    assert!(!output.contains("journalctl -k"), "{output}");
    let context_tail = output
        .split("Runtime context hints visible to Agent")
        .nth(1)
        .unwrap_or("");
    let context_card = context_tail.split('╰').next().unwrap_or(context_tail);
    assert!(!context_card.contains("/tmp/cosh"), "{output}");
}

#[cfg(not(target_os = "linux"))]
#[test]
fn raw_cli_startup_health_live_does_not_render_on_non_linux_by_default() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("Cosh AI Shell"), "{output}");
    assert!(!output.contains("Health check"), "{output}");
    assert!(!output.contains("Health:"), "{output}");
    assert!(!output.contains("platform unsupported"), "{output}");
}

#[cfg(target_os = "linux")]
#[test]
fn raw_cli_startup_health_live_does_not_block_shell_on_linux_by_default() {
    let output = run_raw_cli_with_env(
        "fake",
        "echo after-health-startup\nexit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_HEALTH_SCAN", RAW_CLI_UNSET_ENV),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("Cosh AI Shell"), "{output}");
    assert!(output.contains("after-health-startup"), "{output}");
    assert!(!output.contains("platform unsupported"), "{output}");
}

#[test]
fn raw_cli_startup_hooks_use_zh_language_env() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_STARTUP_HOOKS", "1"),
            ("COSH_SHELL_LANG", "zh-CN"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("检测到 Cargo.toml Rust 项目"), "{output}");
    assert!(output.contains("/skill"), "{output}");
    assert!(!output.contains("启动 hooks:"), "{output}");
    assert!(!output.contains("启动检查结果"), "{output}");
    assert!(!output.contains("只检查了轻量启动上下文"), "{output}");
    for label in [
        "Startup hooks:",
        "Startup findings",
        "Rust project detected",
        "No startup findings from built-in read-only checks",
        "only inspected lightweight startup context",
    ] {
        assert!(
            !output.contains(label),
            "startup English UI label leaked: {label}\n{output}"
        );
    }
}

#[test]
fn raw_cli_startup_hooks_no_findings_use_zh_language_env() {
    let cwd = temp_shell_home("startup-hooks-no-findings");
    let output = run_raw_cli_with_args_env_current_dir_and_delayed_input(
        "fake",
        &[],
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_STARTUP_HOOKS", "1"),
            ("COSH_SHELL_LANG", "zh-CN"),
            ("TERM", "xterm-256color"),
        ],
        &cwd,
        vec![(b"exit\n".to_vec(), Duration::ZERO)],
    );

    assert!(output.contains("Cosh AI Shell"), "{output}");
    for hidden in [
        "启动 hooks:",
        "启动检查结果",
        "未发现启动项",
        "No startup findings",
    ] {
        assert!(
            !output.contains(hidden),
            "quiet startup check leaked {hidden}: {output}"
        );
    }
}

#[test]
fn raw_cli_default_agent_mode_defers_safe_fallback_tool() {
    let home = temp_shell_home("default-agent-auto");
    let home_str = home.to_string_lossy().to_string();
    let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
        "fake",
        &[],
        &[
            ("HOME", &home_str),
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_LANG", "en-US"),
        ],
        Path::new(env!("CARGO_MANIFEST_DIR")),
        &[
            ("cosh-osc$ ", b"?? request safe shell tool\n"),
            ("Deferred req-1", b""),
            ("cosh-osc$ ", b"exit\n"),
        ],
    );

    assert!(output.contains("approval: auto"), "{output}");
    assert!(!output.contains("Analysis: smart"), "{output}");
    assert!(output.contains("Deferred req-1"), "{output}");
    assert!(output.contains("$ pwd"), "{output}");
    assert!(!output.contains("Approval req-"), "{output}");
    assert!(!output.contains("[ Allow once ]"), "{output}");
    assert!(!output.contains("Approved req-1"), "{output}");
    assert!(!output.contains("Auto-approved req-1"), "{output}");
    assert!(!output.contains("Bash tool sent to shell"), "{output}");
    assert!(
        !output.contains("evidence: ShellCommandCompleted"),
        "{output}"
    );
}

#[test]
fn raw_cli_raw_run_without_adapter_uses_cosh_core_default_adapter() {
    let home = temp_shell_home("cosh-core-default-adapter");
    let bin_dir = home.join("bin");
    fs::create_dir_all(&bin_dir).unwrap();
    let cosh_core_path = bin_dir.join("cosh-core");
    write_executable(
        &cosh_core_path,
        r#"#!/bin/sh
read -r init
case "$init" in
  *'"subtype":"initialize"'*) ;;
  *) printf '%s\n' '{"type":"result","subtype":"error","session_id":"sess-cosh-core-default","is_error":true,"result":"missing initialize"}'; exit 1 ;;
esac
printf '%s\n' '{"type":"control_response","response":{"subtype":"success","request_id":"init-1","response":{"subtype":"initialize","capabilities":{"can_handle_can_use_tool":true,"can_handle_host_executed_shell_tool_result":true}}}}'
printf '%s\n' '{"type":"system","subtype":"init","session_id":"sess-cosh-core-default","model":"cosh-core-test"}'
read -r user_message
case "$user_message" in
  *cosh-core-default-adapter-smoke*)
    printf '%s\n' '{"type":"assistant","session_id":"sess-cosh-core-default","message":{"content":[{"type":"text","text":"Cosh-core default adapter reached via implicit raw."}]}}'
    printf '%s\n' '{"type":"result","subtype":"success","session_id":"sess-cosh-core-default","is_error":false,"result":"done"}'
    exit 0
    ;;
esac
printf '%s\n' '{"type":"result","subtype":"error","session_id":"sess-cosh-core-default","is_error":true,"result":"unexpected prompt"}'
"#,
    );

    let home_str = home.to_string_lossy().to_string();
    let cosh_core_path_str = cosh_core_path.to_string_lossy().to_string();
    let output = run_raw_cli_default_with_args_env_and_delayed_input(
        &["--run"],
        &[
            ("HOME", &home_str),
            ("COSH_CORE_PATH", &cosh_core_path_str),
            ("COSH_SHELL_STARTUP_BANNER", "1"),
        ],
        vec![
            (
                b"?? cosh-core-default-adapter-smoke\n".to_vec(),
                Duration::from_millis(500),
            ),
            (b"/debug session\n".to_vec(), Duration::from_millis(500)),
            (b"exit\n".to_vec(), Duration::from_millis(500)),
        ],
    );
    let _ = fs::remove_dir_all(&home);

    assert!(output.contains("adapter: cosh-core"), "{output}");
    assert!(
        output.contains("Cosh-core default adapter reached via implicit raw."),
        "{output}"
    );
    assert!(output.contains("provider invocation:"), "{output}");
    assert!(
        output.contains("cosh-raw-cli-cosh-core-default-adapter"),
        "{output}"
    );
    assert!(output.contains("/bin/cosh-core"), "{output}");
    assert!(!output.contains("Adapter: fake"), "{output}");
    assert!(!output.contains("unexpected prompt"), "{output}");
    assert!(!output.contains("failed to run cosh-core"), "{output}");
}

#[test]
fn raw_cli_startup_hooks_render_markdown_findings_without_running_commands() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_STARTUP_HOOKS", "1"),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(
        output.contains("Rust project detected from Cargo.toml"),
        "{output}"
    );
    assert!(output.contains("/skill"), "{output}");
    assert!(!output.contains("Startup hooks:"), "{output}");
    assert!(!output.contains("Startup findings"), "{output}");
    assert!(
        !output.contains("only inspected lightweight startup context"),
        "{output}"
    );
    assert!(
        !output.contains("Read-only startup checks."),
        "hook findings should be inline, not a separate panel: {output}"
    );
    assert!(!output.contains("No command ran."), "{output}");
    assert!(!output.contains("Thinking..."), "{output}");
    assert!(!output.contains("bash:"), "{output}");
}

#[test]
fn raw_cli_startup_banner_reports_selected_zsh_shell() {
    if Command::new("zsh").arg("--version").output().is_err() {
        return;
    }

    let output = run_raw_cli_with_args_and_env(
        "fake",
        &["--shell", "zsh"],
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
        ],
    );

    assert!(output.contains("Cosh AI Shell"), "{output}");
    assert!(output.contains("Shell: zsh"), "{output}");
    assert!(!output.contains("Shell: bash"), "{output}");
    assert!(!output.contains("zsh: command not found"), "{output}");
}

#[test]
fn raw_cli_shell_arg_can_select_zsh_raw_host() {
    if Command::new("zsh").arg("--version").output().is_err() {
        return;
    }

    let output = run_raw_cli_with_args_and_env(
        "fake",
        &["--shell", "zsh"],
        "echo zsh-cli:$ZSH_VERSION\nexit\n",
        &[("SHELL", "/bin/bash"), ("TERM", "xterm-256color")],
    );

    assert!(output.contains("zsh-cli:5"), "{output}");
    assert!(!output.contains("Thinking..."), "{output}");
    assert!(!output.contains("\x1b]1337;COSH;"), "{output}");
}

#[test]
fn raw_cli_unsupported_shell_reports_error_without_starting_bash() {
    assert_raw_cli_rejects_shell_args(
        &["raw", "fake", "--shell", "fish"],
        "unsupported raw shell: fish; supported shells: bash, zsh",
    );
}

#[test]
fn raw_cli_adapter_failure_keeps_shell_usable() {
    let output = run_raw_cli_with_input(
        "fake",
        "?? backend unavailable\n\
         echo after-backend-unavailable\n\
         exit 0\n",
    );

    assert!(output.contains("fake backend unavailable"), "{output}");
    assert!(output.contains("after-backend-unavailable"), "{output}");
    assert!(!output.contains("bash: ??"), "{output}");
    assert!(
        !output.contains("The command ?? backend unavailable failed"),
        "{output}"
    );
    assert!(!output.contains("Command failed:"), "{output}");
}

#[test]
fn raw_cli_backend_unavailable_uses_zh_language_env() {
    let output = run_raw_cli_with_env(
        "fake",
        "?? backend unavailable\n\
         echo after-backend-unavailable\n\
         exit 0\n",
        &[("COSH_SHELL_LANG", "zh-CN")],
    );

    assert!(output.contains("正在思考..."), "{output}");
    assert!(output.contains("Agent 回复"), "{output}");
    assert!(output.contains("治理"), "{output}");
    assert!(output.contains("fake backend unavailable"), "{output}");
    assert!(output.contains("after-backend-unavailable"), "{output}");
    assert!(!output.contains("Thinking..."), "{output}");
    assert!(!output.contains("Agent response:"), "{output}");
    assert!(!output.contains("bash: ??"), "{output}");
    assert!(
        !output.contains("The command ?? backend unavailable failed"),
        "{output}"
    );
    assert!(!output.contains("Command failed:"), "{output}");
}

#[test]
fn raw_cli_adapter_error_keeps_shell_usable() {
    let output = run_raw_cli_with_input(
        "fake",
        "?? adapter crash\n\
         echo after-adapter-crash\n\
         exit 0\n",
    );

    assert!(output.contains("fake adapter crashed"), "{output}");
    assert!(output.contains("after-adapter-crash"), "{output}");
    assert!(!output.contains("bash: ??"), "{output}");
    assert!(
        !output.contains("The command ?? adapter crash failed"),
        "{output}"
    );
    assert!(!output.contains("Command failed:"), "{output}");
}

#[test]
fn raw_cli_missing_shell_arg_reports_error_without_starting_bash() {
    assert_raw_cli_rejects_shell_args(
        &["raw", "fake", "--shell"],
        "missing value for --shell; supported shells: bash, zsh",
    );
}

fn first_health_prompt(output: &str) -> Option<String> {
    let plain = strip_ansi_escape(output);
    let mut lines = plain
        .lines()
        .skip_while(|line| !line.contains("Ask directly"));
    lines.next()?;
    let row = lines.find(|line| !line.trim().is_empty())?.trim();
    let unmarked = row.strip_prefix('›').unwrap_or(row).trim_start();
    Some(
        match unmarked.split_once(". ") {
            Some((number, question)) if number.chars().all(|ch| ch.is_ascii_digit()) => question,
            _ => unmarked,
        }
        .to_string(),
    )
}

fn compact_without_box_chars(output: &str) -> String {
    strip_ansi_escape(output)
        .chars()
        .map(|ch| {
            if matches!(ch, '│' | '╭' | '╰' | '─' | '╮' | '╯') {
                ' '
            } else {
                ch
            }
        })
        .collect::<String>()
        .split_whitespace()
        .collect::<Vec<_>>()
        .join(" ")
}

fn box_line_widths(output: &str) -> Vec<usize> {
    strip_ansi_escape(output)
        .replace('\r', "\n")
        .lines()
        .filter_map(|line| {
            let trimmed = line.trim_end();
            if trimmed.starts_with('╭') || trimmed.starts_with('╰') || trimmed.starts_with('│')
            {
                Some(terminal_display_width(trimmed))
            } else {
                None
            }
        })
        .collect()
}

fn terminal_display_width(line: &str) -> usize {
    Span::raw(line).width()
}

fn assert_raw_cli_rejects_shell_args(args: &[&str], expected: &str) {
    let binary = env!("CARGO_BIN_EXE_cosh-shell");
    let output = raw_cli_command(binary)
        .args(args)
        .stdin(Stdio::piped())
        .stdout(Stdio::piped())
        .stderr(Stdio::piped())
        .output()
        .expect("run shell selection error case");

    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(!output.status.success(), "stdout={stdout}\nstderr={stderr}");
    assert_eq!(
        output.status.code(),
        Some(2),
        "stdout={stdout}\nstderr={stderr}"
    );
    assert!(
        stderr.contains(expected),
        "stdout={stdout}\nstderr={stderr}"
    );
    assert!(
        !stdout.contains("cosh-osc$"),
        "stdout={stdout}\nstderr={stderr}"
    );
    assert!(
        !stderr.contains("bash:"),
        "stdout={stdout}\nstderr={stderr}"
    );
}

#[test]
fn raw_cli_startup_health_unusable_history_keeps_facts_without_inviting() {
    use std::os::unix::fs::symlink;
    for kind in ["corrupt", "fifo", "symlink", "oversized"] {
        let home = private_startup_health_home("unusable-history");
        let history = home.join("health-suppression");
        match kind {
            "corrupt" => fs::write(&history, "broken history\n").unwrap(),
            "fifo" => {
                nix::unistd::mkfifo(&history, nix::sys::stat::Mode::from_bits_truncate(0o600))
                    .unwrap()
            }
            "symlink" => {
                let target = home.join("target");
                fs::write(&target, "keep").unwrap();
                symlink(target, &history).unwrap();
            }
            _ => fs::write(&history, vec![b'x'; 128 * 1024 + 1]).unwrap(),
        }
        let before = if kind == "fifo" {
            None
        } else {
            Some(fs::read(&history).unwrap())
        };
        let output = run_raw_cli_with_args_env_current_dir_and_marker_input(
            "fake",
            &[],
            &[
                ("COSH_SHELL_STARTUP_BANNER", "1"),
                ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-warning"),
                (
                    "COSH_SHELL_HEALTH_SUPPRESSION_STORE",
                    history.to_str().unwrap(),
                ),
                ("COSH_SHELL_LANG", "en-US"),
                ("TERM", "xterm-256color"),
                ("COSH_SHELL_ISOLATED", "0"),
            ],
            &home,
            &[("Health check", b"exit\n")],
        );
        assert!(output.contains("Health check"), "{kind}: {output}");
        assert!(!output.contains("Ask directly"), "{kind}: {output}");
        if let Some(before) = before {
            assert_eq!(fs::read(&history).unwrap(), before);
        }
        fs::remove_dir_all(&home).unwrap();
    }
}

#[test]
fn raw_cli_startup_banner_blank_line_above_logo_and_single_below_health() {
    let output = run_raw_cli_with_env(
        "fake",
        "exit\n",
        &[
            ("COSH_SHELL_STARTUP_BANNER", "1"),
            ("COSH_SHELL_LANG", "en-US"),
            ("TERM", "xterm-256color"),
            ("COSH_SHELL_ISOLATED", "0"),
            ("COSH_SHELL_HEALTH_SCAN", "fixture:linux-healthy"),
            ("NO_COLOR", "1"),
        ],
    );
    assert!(output.contains("Health check"), "{output}");
    let lines: Vec<&str> = output.split('\n').collect();
    let logo = lines
        .iter()
        .position(|line| line.contains("██████╗"))
        .expect("startup logo");
    assert!(logo > 0, "logo must not be the first line: {output}");
    assert!(
        !lines[logo].contains("\x1b[2K"),
        "logo shares the cleared prompt line, no blank line above: {output}"
    );
    assert!(
        lines[logo - 1].contains("\x1b[2K"),
        "expected a cleared blank line above the logo: {output}"
    );
    let bottom = lines
        .iter()
        .rposition(|line| line.contains('╰') && line.contains('╯'))
        .expect("health panel bottom border");
    let blanks = lines[bottom + 1..]
        .iter()
        .take_while(|line| line.trim_matches('\r').is_empty())
        .count();
    assert_eq!(
        blanks, 1,
        "exactly one blank line below the health panel: {output}"
    );
}
