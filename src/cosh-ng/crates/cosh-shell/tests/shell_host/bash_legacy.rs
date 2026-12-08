use super::*;
use std::sync::mpsc;

struct LegacyPtyInput(mpsc::Receiver<Vec<u8>>, io::Cursor<Vec<u8>>);

impl Read for LegacyPtyInput {
    fn read(&mut self, buffer: &mut [u8]) -> io::Result<usize> {
        let read = self.1.read(buffer)?;
        if read != 0 || buffer.is_empty() {
            return Ok(read);
        }
        self.1 = match self.0.recv_timeout(Duration::from_secs(15)) {
            Ok(bytes) => io::Cursor::new(bytes),
            Err(mpsc::RecvTimeoutError::Disconnected) => return Ok(0),
            Err(error) => return Err(io::Error::new(io::ErrorKind::TimedOut, error)),
        };
        self.1.read(buffer)
    }
}

fn send_legacy_input(sender: &mpsc::Sender<Vec<u8>>, bytes: &[u8]) -> io::Result<()> {
    sender
        .send(bytes.to_vec())
        .map_err(|error| io::Error::other(error.to_string()))
}

const LEGACY_PROMPT: &str = "legacy$ ";

fn rendered_input_matches(rendered: &[u8], winsize: nix::pty::Winsize, expected: &str) -> bool {
    let mut parser = vt100::Parser::new(winsize.ws_row, winsize.ws_col, 0);
    parser.process(rendered);
    let screen = parser.screen();
    let (row, col) = screen.cursor_position();
    screen.contents_between(row, 0, row, col) == expected
}

#[test]
fn legacy_prompt_readiness_ignores_terminal_mode_sequences() {
    let config = ShellHostConfig::new("legacy-prompt-readiness", std::path::PathBuf::new());
    assert!(rendered_input_matches(
        b"\x1b[?2004hlegacy$ \x1b[>4;1m",
        config.winsize,
        LEGACY_PROMPT,
    ));
    assert!(!rendered_input_matches(
        b"legacy$ typed input\x1b[>4;1m",
        config.winsize,
        LEGACY_PROMPT,
    ));
}

fn legacy_prompt_count(events: &[ShellEvent]) -> usize {
    events
        .iter()
        .filter(|event| event.kind == ShellEventKind::ShellReady)
        .count()
}

enum ReadyToType {
    Prompt,
    Echo(&'static str),
}

fn run_legacy_pty_steps(
    config: &ShellHostConfig,
    steps: &[(ReadyToType, &[u8])],
    rendered: &mut Vec<u8>,
) -> ShellHostOutput {
    let (sender, receiver) = mpsc::channel();
    let mut next = 0;
    let mut previous_prompts = 0;
    let mut previous_output = 0;
    let output = run_raw_relay_bash_with_observer(
        config,
        LegacyPtyInput(receiver, io::Cursor::default()),
        &mut *rendered,
        |events, rendered| {
            let Some((readiness, input)) = steps.get(next) else {
                return Ok(());
            };
            if rendered.len() == previous_output {
                return Ok(());
            }
            let prompts = legacy_prompt_count(events);
            let ready = match readiness {
                ReadyToType::Prompt => {
                    prompts > previous_prompts
                        && rendered_input_matches(rendered, config.winsize, LEGACY_PROMPT)
                }
                ReadyToType::Echo(line) => rendered_input_matches(rendered, config.winsize, line),
            };
            if ready {
                previous_prompts = prompts;
                previous_output = rendered.len();
                next += 1;
                send_legacy_input(&sender, input)?;
            }
            Ok(())
        },
    );
    let terminal = String::from_utf8_lossy(rendered);
    let output = output.unwrap_or_else(|error| panic!("input step {next}: {error}; {terminal}"));
    assert_eq!(next, steps.len(), "{terminal}");
    output
}

fn configured_bash() -> String {
    std::env::var("COSH_TEST_BASH").unwrap_or_else(|_| "bash".to_string())
}

fn bash_lacks_ps0(program: &str) -> bool {
    let probe = Command::new(program)
        .args([
            "--noprofile",
            "--norc",
            "-c",
            "(( BASH_VERSINFO[0] == 4 && ( BASH_VERSINFO[1] == 2 || BASH_VERSINFO[1] == 3 ) ))",
        ])
        .output()
        .expect("probe selected Bash");
    match probe.status.code() {
        Some(0) => true,
        Some(1) => false,
        _ => panic!("could not determine the version of {program}: {probe:?}"),
    }
}

fn legacy_bash_program() -> Option<String> {
    let program = configured_bash();
    if bash_lacks_ps0(&program) {
        return Some(program);
    }
    assert!(
        std::env::var_os("COSH_TEST_BASH").is_none(),
        "COSH_TEST_BASH must select Bash 4.2 or 4.3 for legacy tests"
    );
    eprintln!("SKIP: select Bash 4.2 or 4.3 with COSH_TEST_BASH");
    None
}

#[test]
fn bash_prompt_protocol_accepts_quoted_session_ids() {
    let program = configured_bash();
    let root = tempfile::tempdir().unwrap();
    let mut config =
        ShellHostConfig::new("session\"quote\\slash\ncontrol", root.path().join("work"))
            .with_integration(ShellIntegration::Enhanced)
            .with_env("LC_ALL", "C");
    config.native_mode = false;
    config.bash_path = program;
    let mut rendered = Vec::new();
    let output = run_raw_relay_bash_with_actions(
        &config,
        vec![
            RawRelayAction::wait(Duration::from_millis(100)),
            RawRelayAction::line("exit"),
        ],
        &mut rendered,
    )
    .unwrap();
    assert!(!output
        .events
        .iter()
        .any(|event| event.kind == ShellEventKind::ComponentFailed));
    assert_eq!(output.exit_status, Some(0));
}

#[test]
fn legacy_bash_routes_incremental_slash_without_command_start_claims() {
    let Some(program) = legacy_bash_program() else {
        return;
    };
    let root = tempfile::Builder::new()
        .prefix("cosh-legacy-bash-routing-")
        .tempdir()
        .expect("legacy routing root");
    let home = root.path().join("home");
    std::fs::create_dir(&home).expect("home");
    std::fs::write(home.join(".bashrc"), "PS1='legacy$ '\n").expect("bashrc");
    let mut config = ShellHostConfig::new("legacy-routing", root.path().join("work"))
        .with_integration(ShellIntegration::Enhanced)
        .with_env("HOME", home.display().to_string())
        .with_env("PATH", "/usr/bin:/bin")
        .with_env("LC_ALL", "C");
    config.bash_path = program;
    config.slash_via_shell = true;
    let mut rendered = Vec::new();
    let output = run_legacy_pty_steps(
        &config,
        &[
            (ReadyToType::Prompt, b"/"),
            (ReadyToType::Echo("legacy$ /"), b"h"),
            (ReadyToType::Echo("legacy$ /h"), b"e"),
            (ReadyToType::Echo("legacy$ /he"), b"l"),
            (ReadyToType::Echo("legacy$ /hel"), b"p"),
            (ReadyToType::Echo("legacy$ /help"), b"\n"),
            (ReadyToType::Prompt, b"/hep\x1b[Dl\x1b[F"),
            (ReadyToType::Echo("legacy$ /help"), b"\n"),
            (ReadyToType::Prompt, b"\x1b[A"),
            (ReadyToType::Echo("legacy$ /help"), b"\n"),
            (ReadyToType::Prompt, b"Explain disk usage\n"),
            (ReadyToType::Prompt, b"(printf 'SUBSHELL_%s\\n' OK)\n"),
            (ReadyToType::Prompt, b"exit\n"),
        ],
        &mut rendered,
    );
    let terminal = String::from_utf8_lossy(&rendered);
    for input in ["/help", "Explain disk usage"] {
        assert!(
            output.events.iter().any(|event| {
                event.kind == ShellEventKind::UserInputIntercepted
                    && event.input.as_deref() == Some(input)
            }),
            "missing intercept for {input}: {terminal}"
        );
    }
    assert_eq!(
        output
            .events
            .iter()
            .filter(|event| {
                event.kind == ShellEventKind::UserInputIntercepted
                    && event.input.as_deref() == Some("/help")
            })
            .count(),
        3,
        "incremental, edited, and recalled slash must all be intercepted: {terminal}"
    );
    assert!(!terminal.contains("cannot find keymap"), "{terminal}");
    assert!(!terminal.contains("__cosh_slash_guard__"), "{terminal}");
    assert!(!terminal.contains("bash: /help"), "{terminal}");
    assert!(terminal.contains("SUBSHELL_OK"), "{terminal}");
    assert!(!output
        .events
        .iter()
        .any(|event| event.kind == ShellEventKind::CommandStarted));
    assert!(
        terminal.contains("command observation is unavailable"),
        "{terminal}"
    );
    assert_eq!(output.exit_status, Some(0), "{terminal}");
}

#[test]
fn legacy_bash_preserves_errexit_and_user_debug_trap() {
    let Some(program) = legacy_bash_program() else {
        return;
    };
    let root = tempfile::Builder::new()
        .prefix("cosh-legacy-bash-errexit-")
        .tempdir()
        .expect("legacy errexit root");
    let home = root.path().join("home");
    std::fs::create_dir(&home).expect("home");
    std::fs::write(
        home.join(".bashrc"),
        "PS1='legacy$ '\nshopt -s extdebug\n\
         trap 'printf \"%s\\n\" \"$BASH_COMMAND\" >> \"$HOME/debug.log\"; \
         [[ $BASH_COMMAND != _cosh_guard_slash_submission ]]' DEBUG\n",
    )
    .expect("bashrc");
    let mut config = ShellHostConfig::new("legacy-errexit", root.path().join("work"))
        .with_integration(ShellIntegration::Enhanced)
        .with_env("HOME", home.display().to_string())
        .with_env("PATH", "/usr/bin:/bin")
        .with_env("LC_ALL", "C");
    config.bash_path = program;
    let mut rendered = Vec::new();
    let output = run_legacy_pty_steps(
        &config,
        &[
            (
                ReadyToType::Prompt,
                b"set -e; false || printf 'OR_%s\\n' RHS; printf 'AFTER_%s\\n' OK\n",
            ),
            (ReadyToType::Prompt, b"set -x\n"),
            (ReadyToType::Prompt, b"printf 'TRACE_%s\\n' OK\n"),
            (ReadyToType::Prompt, b"set +x\n"),
            (
                ReadyToType::Prompt,
                b"set +e; trap - DEBUG; printf 'TRAP_%s\\n' CLEARED\n",
            ),
            (ReadyToType::Prompt, b"Explain disk usage\n"),
            (ReadyToType::Prompt, b"exit\n"),
        ],
        &mut rendered,
    );
    let terminal = String::from_utf8_lossy(&rendered);
    assert!(terminal.contains("OR_RHS"), "{terminal}");
    assert!(terminal.contains("AFTER_OK"), "{terminal}");
    assert!(terminal.contains("TRACE_OK"), "{terminal}");
    assert!(terminal.contains("TRAP_CLEARED"), "{terminal}");
    assert!(!terminal.contains("_cosh_bash42_preexec"), "{terminal}");
    assert!(!terminal.contains("COSH_MARKER_TOKEN="), "{terminal}");
    assert!(
        output.events.iter().any(|event| {
            event.kind == ShellEventKind::UserInputIntercepted
                && event.input.as_deref() == Some("Explain disk usage")
        }),
        "{terminal}"
    );
    assert_eq!(output.exit_status, Some(0), "{terminal}");
    let debug = std::fs::read_to_string(home.join("debug.log")).expect("user debug log");
    assert!(debug.contains("false"), "{debug}");
    assert!(!debug.contains("_cosh_guard_slash_submission"), "{debug}");
}

#[test]
fn legacy_bash_tracks_readline_after_slow_startup_and_mode_changes() {
    let Some(program) = legacy_bash_program() else {
        return;
    };
    let root = tempfile::tempdir().unwrap();
    let home = root.path().join("home");
    std::fs::create_dir(&home).unwrap();
    std::fs::write(home.join(".bashrc"), "sleep 6\nPS1='legacy$ '\n").unwrap();
    let mut config = ShellHostConfig::new("legacy-slow-startup", root.path().join("work"))
        .with_integration(ShellIntegration::Enhanced)
        .with_env("HOME", home.display().to_string())
        .with_env("PATH", "/usr/bin:/bin")
        .with_env("LC_ALL", "C");
    config.bash_path = program;
    config.slash_via_shell = true;
    config.raw_action_watchdog = Duration::from_secs(15);
    let mut rendered = Vec::new();
    let output = run_raw_relay_bash_with_actions(
        &config,
        vec![
            RawRelayAction::wait(Duration::from_secs(2)),
            RawRelayAction::line("/help"),
            RawRelayAction::wait(Duration::from_millis(200)),
            RawRelayAction::line("set +o emacs; set +o vi"),
            RawRelayAction::wait(Duration::from_millis(200)),
            RawRelayAction::line("/help"),
            RawRelayAction::wait(Duration::from_millis(200)),
            RawRelayAction::line(" printf 'native\\n' > \"$HOME/mode-result\""),
            RawRelayAction::wait(Duration::from_millis(200)),
            RawRelayAction::line("set -o emacs"),
            RawRelayAction::wait(Duration::from_millis(200)),
            RawRelayAction::line("Explain disk usage"),
            RawRelayAction::wait(Duration::from_millis(200)),
            RawRelayAction::line("exit"),
        ],
        &mut rendered,
    )
    .unwrap();
    let terminal = String::from_utf8_lossy(&rendered);
    for (input, expected_count) in [("/help", 2), ("Explain disk usage", 1)] {
        assert_eq!(
            output
                .events
                .iter()
                .filter(|event| {
                    event.kind == ShellEventKind::UserInputIntercepted
                        && event.input.as_deref() == Some(input)
                })
                .count(),
            expected_count,
            "wrong intercept count for {input}: {terminal}"
        );
    }
    assert_eq!(
        std::fs::read_to_string(home.join("mode-result")).unwrap(),
        "native\n"
    );
    assert_eq!(output.exit_status, Some(0), "{terminal}");
}

#[test]
fn legacy_bash_records_each_slash_once_without_evicting_extra_history() {
    let Some(program) = legacy_bash_program() else {
        return;
    };
    for (control, ignore, preload, previous) in [
        ("ignorespace", "", "", None),
        ("ignoredups", "", "", None),
        ("erasedups", "", "", None),
        ("ignoredups", "", "history -s /help", None),
        ("", ":/help", "", Some(": second-native-command\n")),
    ] {
        let root = tempfile::tempdir().unwrap();
        let home = root.path().join("home");
        std::fs::create_dir(&home).unwrap();
        std::fs::write(
            home.join(".bashrc"),
            format!("PS1='legacy$ '\nHISTSIZE=2\nHISTCONTROL={control}\nHISTIGNORE='history >*{ignore}'\nhistory -s prior-native-command\n{preload}\n"),
        )
        .unwrap();
        let mut config = ShellHostConfig::new("legacy-history-once", root.path().join("work"))
            .with_integration(ShellIntegration::Enhanced)
            .with_env("HOME", home.display().to_string())
            .with_env("PATH", "/usr/bin:/bin")
            .with_env("LC_ALL", "C");
        config.bash_path = program.clone();
        let mut rendered = Vec::new();
        let mut steps: Vec<(ReadyToType, &[u8])> = Vec::new();
        if let Some(previous) = previous {
            steps.push((ReadyToType::Prompt, previous.as_bytes()));
        }
        steps.extend([
            (ReadyToType::Prompt, b"/help\n".as_slice()),
            (ReadyToType::Prompt, b"history > \"$HOME/native-history\"\n"),
            (ReadyToType::Prompt, b"exit\n"),
        ]);
        let output = run_legacy_pty_steps(&config, &steps, &mut rendered);
        let history = std::fs::read_to_string(home.join("native-history")).unwrap();
        assert_eq!(
            history.matches("/help").count(),
            usize::from(ignore.is_empty()),
            "{control} {ignore}: {history}"
        );
        assert!(
            history.contains("prior-native-command"),
            "{control}: {history}"
        );
        if let Some(previous) = previous {
            assert!(history.contains(previous.trim_end()), "{history}");
        }
        assert!(
            !history.contains("__cosh_slash_guard__"),
            "{control}: {history}"
        );
        assert_eq!(output.exit_status, Some(0));
    }
}

#[test]
fn modern_bash_keeps_the_native_shell_version_binding() {
    let program = configured_bash();
    if bash_lacks_ps0(&program) {
        return;
    }
    let root = tempfile::Builder::new()
        .prefix("cosh-modern-bash-binding-")
        .tempdir()
        .expect("binding root");
    let mut config = ShellHostConfig::new("modern-binding", root.path().join("work"))
        .with_integration(ShellIntegration::Enhanced)
        .with_env("PATH", "/usr/bin:/bin")
        .with_env("LC_ALL", "C");
    config.native_mode = false;
    config.bash_path = program;
    let mut rendered = Vec::new();
    let output = run_raw_relay_bash_with_actions(
        &config,
        vec![
            RawRelayAction::wait(Duration::from_millis(150)),
            RawRelayAction::line("bind -m emacs-standard -q display-shell-version"),
            RawRelayAction::line("exit"),
        ],
        &mut rendered,
    )
    .expect("modern binding relay");
    let terminal = String::from_utf8_lossy(&rendered);
    assert!(
        terminal.contains("display-shell-version can be invoked via"),
        "{terminal}"
    );
    assert!(terminal.contains("\\C-x\\C-v"), "{terminal}");
    assert!(
        !terminal.contains("command observation is unavailable"),
        "{terminal}"
    );
    assert_eq!(output.exit_status, Some(0), "{terminal}");
}

#[test]
fn legacy_bash_routes_accepted_input_not_excluded_or_imported_history() {
    let Some(program) = legacy_bash_program() else {
        return;
    };
    let root = tempfile::Builder::new()
        .prefix("cosh-legacy-stale-history-")
        .tempdir()
        .expect("stale history root");
    let home = root.path().join("home");
    std::fs::create_dir(&home).expect("home");
    std::fs::write(
        home.join(".bashrc"),
        "PS1='stale$ '\nHISTIGNORE='Explain*'\nhistory -s 'Explain repeat an old task'\n",
    )
    .expect("bashrc");
    let mut config = ShellHostConfig::new("legacy-stale-history", root.path().join("work"))
        .with_integration(ShellIntegration::Enhanced)
        .with_env("HOME", home.display().to_string())
        .with_env("PATH", "/usr/bin:/bin")
        .with_env("LC_ALL", "C");
    config.bash_path = program;
    config.slash_via_shell = true;
    config.raw_action_watchdog = Duration::from_secs(10);
    let mut rendered = Vec::new();
    let output = run_raw_relay_bash_with_actions(
        &config,
        vec![
            RawRelayAction::wait(Duration::from_millis(150)),
            RawRelayAction::line("Explain retry the current task"),
            RawRelayAction::wait(Duration::from_millis(250)),
            RawRelayAction::line("history -c"),
            RawRelayAction::wait(Duration::from_millis(250)),
            RawRelayAction::line("Explain with empty history"),
            RawRelayAction::wait(Duration::from_millis(250)),
            RawRelayAction::line("exit"),
        ],
        &mut rendered,
    )
    .expect("stale history relay");
    let intercepted = output
        .events
        .iter()
        .filter_map(|event| {
            (event.kind == ShellEventKind::UserInputIntercepted
                && event.component.as_deref() == Some("natural_language"))
            .then_some(event.input.as_deref())
            .flatten()
        })
        .collect::<Vec<_>>();
    assert_eq!(
        intercepted,
        [
            "Explain retry the current task",
            "Explain with empty history"
        ],
        "{}",
        String::from_utf8_lossy(&rendered)
    );
}

#[test]
fn legacy_bash_keeps_input_typed_while_busy_shell_owned() {
    let Some(program) = legacy_bash_program() else {
        return;
    };
    let root = tempfile::tempdir().unwrap();
    let home = root.path().join("home");
    std::fs::create_dir(&home).unwrap();
    std::fs::write(home.join(".bashrc"), "PS1='legacy$ '\n").unwrap();
    let mut config = ShellHostConfig::new("legacy-typeahead", root.path().join("work"))
        .with_integration(ShellIntegration::Enhanced)
        .with_env("HOME", home.display().to_string())
        .with_env("PATH", "/usr/bin:/bin")
        .with_env("LC_ALL", "C");
    config.bash_path = program;
    config.slash_via_shell = true;

    let (sender, receiver) = mpsc::channel();
    let mut step = 0;
    let mut busy_prompt_count = 0;
    let mut rendered = Vec::new();
    let output = run_raw_relay_bash_with_observer(
        &config,
        LegacyPtyInput(receiver, io::Cursor::default()),
        &mut rendered,
        |events, rendered| {
            let prompts = legacy_prompt_count(events);
            let terminal = String::from_utf8_lossy(rendered);
            match step {
                0 if prompts > 0
                    && rendered_input_matches(rendered, config.winsize, LEGACY_PROMPT) =>
                {
                    step = 1;
                    busy_prompt_count = prompts;
                    send_legacy_input(
                        &sender,
                        b"printf '%s\\n' __LEGACY_BUSY__; for ((i=0; i<200; i++)); do [[ -e \"$HOME/release\" ]] && break; sleep 0.05; done; [[ -e \"$HOME/release\" ]] || exit 93\n",
                    )?;
                }
                1 if terminal.contains("\r\n__LEGACY_BUSY__\r\n") => {
                    assert_eq!(prompts, busy_prompt_count, "Bash must still be busy");
                    step = 2;
                    send_legacy_input(&sender, b"Explain input typed ahead\n")?;
                }
                2 if terminal.contains("Explain input typed ahead\r\n") => {
                    assert_eq!(
                        prompts, busy_prompt_count,
                        "input was echoed before readiness"
                    );
                    step = 3;
                    std::fs::write(home.join("release"), b"")?;
                }
                3 if prompts >= busy_prompt_count + 2
                    && terminal.contains("Explain: command not found")
                    && rendered_input_matches(rendered, config.winsize, LEGACY_PROMPT) =>
                {
                    step = 4;
                    send_legacy_input(&sender, b"Explain input at the prompt\n")?;
                }
                4 if prompts >= busy_prompt_count + 3
                    && rendered_input_matches(rendered, config.winsize, LEGACY_PROMPT) =>
                {
                    step = 5;
                    send_legacy_input(&sender, b"exit\n")?;
                }
                _ => {}
            }
            Ok(())
        },
    );
    let terminal = String::from_utf8_lossy(&rendered);
    let output = output.unwrap_or_else(|error| panic!("step {step}: {error}; {terminal}"));
    let intercepted: Vec<_> = output
        .events
        .iter()
        .filter(|event| event.kind == ShellEventKind::UserInputIntercepted)
        .filter_map(|event| event.input.as_deref())
        .collect();
    assert_eq!(step, 5, "{terminal}");
    assert_eq!(intercepted, ["Explain input at the prompt"], "{terminal}");
    assert_eq!(output.exit_status, Some(0), "{terminal}");
}

#[test]
fn legacy_bash_keeps_oversized_readline_input_shell_owned() {
    let output = run_legacy_marker_fixture(
        r#"
printf -v padding '%16384s' ''
READLINE_LINE="${padding}Explain disk usage"
_cosh_guard_slash_submission
command_not_found_handle Explain disk usage
status=$?
if [[ "$status" != 127 || -n "${_COSH_SUBMITTED_LINE+x}" ]]; then
  printf 'Oversized input was not delegated and consumed (status %s)\n' "$status" >&2
  exit 1
fi
READLINE_LINE=' Explain the next task'
_cosh_guard_slash_submission
command_not_found_handle Explain the next task
READLINE_LINE='  Explain a private task'
_cosh_guard_private_slash_submission
command_not_found_handle Explain a private task
"#,
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stderr}");
    assert!(stderr.contains("Explain: command not found"), "{stderr}");
    assert_eq!(stdout.matches("\"event\":\"intercept\"").count(), 2);
    assert!(stdout.contains("\"command\":\" Explain the next task\""));
    assert!(stdout.contains("\"command\":\" Explain a private task\""));
}

#[test]
fn legacy_bash_clears_readline_input_at_a_throttled_prompt() {
    let output = run_legacy_marker_fixture(
        r#"
READLINE_LINE=' Explain the previous task'
_cosh_guard_slash_submission
_cosh_memory_overage() { return 0; }
_cosh_precmd_marker 0
command_not_found_handle Explain the next task
[[ "$?" == 127 ]]
"#,
    );
    let stdout = String::from_utf8_lossy(&output.stdout);
    let stderr = String::from_utf8_lossy(&output.stderr);
    assert!(output.status.success(), "{stdout:?} {stderr}");
    assert!(stderr.contains("Explain: command not found"), "{stderr}");
    assert!(!stdout.contains("\"event\":\"intercept\""), "{stdout:?}");
}

fn run_legacy_marker_fixture(commands: &str) -> std::process::Output {
    let root = tempfile::tempdir().unwrap();
    let mut script = super::input_intent::shell_intent_helpers();
    script.push_str(concat!(
        include_str!("../../src/shell_host/marker/bash.sh"),
        include_str!("../../src/shell_host/marker/bash_prompt.sh"),
        "\n_COSH_LEGACY_BASH_READLINE=1\n: > \"$COSH_ASSISTANCE_STATE_FILE\"\n"
    ));
    script.push_str(commands);
    Command::new(configured_bash())
        .args(["--noprofile", "--norc", "-ic", &script])
        .env("HOME", root.path())
        .env("HISTFILE", "/dev/null")
        .env("LC_ALL", "C")
        .env("COSH_SHELL_ISOLATED", "1")
        .env("COSH_SESSION_AI_ENABLED", "1")
        .env("COSH_RECOVERY_REQUEST_FILE", root.path().join("recovery"))
        .env("COSH_ASSISTANCE_STATE_FILE", root.path().join("assistance"))
        .output()
        .expect("legacy Readline marker")
}
