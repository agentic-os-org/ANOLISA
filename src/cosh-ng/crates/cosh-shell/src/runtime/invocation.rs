//! Invocation-transparency dispatch for the `/usr/bin/cosh` entry.
//!
//! Single source of truth for the installed entry: the reserved `agent`
//! namespace enters the Gateway, the standalone `--help` and `--version`
//! flags are cosh-owned, the TUI is an allowlist, and other shapes
//! preserve shell-owned argv unless a leading cosh-owned `--isolated` requests
//! target-specific startup suppression or fail-closed handling.

use std::ffi::{OsStr, OsString};
use std::os::unix::ffi::OsStrExt;

use super::cli_args::{parse_raw_shell, LaunchOptions, RawShellKind, ResumeLaunch};

mod exec;
mod public_headless;
mod raw;
pub(crate) use exec::{exec_gateway, exec_shell};
use public_headless::PublicHeadlessPlan;
pub(crate) use public_headless::{exec as exec_public_headless, exec_aliyun_cli_credentials};

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) enum Invocation {
    Help,
    /// Exact standalone `--version`: the entry reports the Cosh product
    /// version instead of the inner shell's, matching `cosh-shell --version`.
    Version,
    /// Allowlist hit: start the interactive TUI.
    Tui(TuiEntry),
    /// Everything else: replace this process with the inner shell.
    ExecShell(ExecPlan),
    UsageError(&'static str),
    Guide(Vec<OsString>),
    Login(Vec<OsString>),
    ShellIntegration(&'static str),
    HealthWorker,
    LoginInvitationWorker,
    LoginShellPlanWorker,
    LoginEditor,
    LoginGuideWorker(String),
    LoginLifecycle(Vec<OsString>),
    Health(Vec<OsString>),
    PublicHeadless(PublicHeadlessPlan),
    AliyunCliCredentials,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct GatewayPlan {
    /// Arguments after the reserved `agent` namespace token.
    pub(crate) args: Vec<OsString>,
}

#[derive(Debug, Clone, Default, PartialEq, Eq)]
pub(crate) struct TuiEntry {
    pub(crate) login_argv0: bool,
    pub(crate) adapter_name: Option<String>,
    pub(crate) shell_kind: Option<RawShellKind>,
    pub(crate) launch_options: LaunchOptions,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum ExecOrigin {
    Primary,
    Raw,
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub(crate) struct ExecPlan {
    pub(crate) origin: ExecOrigin,
    /// `--shell` override consumed from the cosh-owned leading options.
    pub(crate) shell_override: Option<OsString>,
    /// argv[0] passed through verbatim (login `-` prefix included) so the
    /// inner shell observes the same `$0` contract as a direct bash call.
    pub(crate) arg0: OsString,
    /// Remaining inner-shell argv. Cosh-owned target metadata is consumed
    /// before this boundary; bytes after the first shell token stay verbatim.
    pub(crate) args: Vec<OsString>,
    /// Translate the cosh-owned isolation contract for the selected shell.
    pub(crate) isolated: bool,
}

/// True when argv[0] names the `/usr/bin/cosh` entry (optionally with the
/// login `-` prefix set by login(1)/su).
pub(crate) fn is_cosh_entry(argv0: &OsStr) -> bool {
    entry_basename(argv0) == b"cosh"
}

/// Remove the reserved `agent` namespace before entering the Gateway.
pub(crate) fn gateway_plan(args: &[OsString]) -> Option<GatewayPlan> {
    (args.first().and_then(|arg| arg.to_str()) == Some("agent")).then(|| GatewayPlan {
        args: args[1..].to_vec(),
    })
}

fn entry_basename(argv0: &OsStr) -> &[u8] {
    let bytes = argv0.as_bytes();
    let bytes = bytes.strip_prefix(b"-").unwrap_or(bytes);
    match bytes.rsplit(|byte| *byte == b'/').next() {
        Some(name) => name,
        None => bytes,
    }
}

fn login_argv0(argv0: &OsStr) -> bool {
    argv0.as_bytes().first() == Some(&b'-')
}

/// Standalone allowlist flags recognized by the classifier. Single vocabulary
/// source used by the classifier and the launch-parser vocabulary-contract
/// test, so adding a flag also checks that launch parsing consumes it.
/// Exec handling remains
/// flag-specific; value-carrying flags (`--shell`, `--resume`) stay explicit.
pub(crate) const TUI_STANDALONE_FLAGS: &[&str] = &["-l", "--login", "--isolated"];

/// Classify one invocation of the transparency contract entry.
///
/// Scan rules (single pass, fail-safe):
/// 1. `--shell <v>` / `--shell=v` is consumed as exec metadata (it selects
///    the inner shell). A missing, empty, or dash-leading value is not
///    consumed: the token is handed to the inner shell verbatim, which
///    reports it as an invalid option.
/// 2. Login flags (`-l`/`--login`) and TUI-only resume flags stay eligible
///    for the TUI and are kept verbatim for the inner shell on the exec side.
///    `--isolated` is cosh-owned target metadata and is translated only after
///    the inner shell is selected.
/// 3. Any other token (options, operands, unknown or future flags, non-UTF-8
///    bytes) short-circuits to `ExecShell` with the remainder untouched, so
///    the worst case for an unclassified shape is native bash.
/// 4. Owned/login flags only: the TUI additionally requires stdin, stdout,
///    and stderr to all be terminals. This is deliberately stricter than
///    bash's own interactivity rule (stdin + stderr, INVOCATION in bash(1)):
///    whenever any fd is not a terminal the invocation degrades to the
///    inner shell verbatim, and interactivity is decided by bash's native
///    rule on the real fd topology — so equivalence holds on every
///    topology, and the TUI only claims fully terminal-backed sessions.
pub(crate) fn classify_invocation(
    argv0: &OsStr,
    args: &[OsString],
    stdin_tty: bool,
    stdout_tty: bool,
    stderr_tty: bool,
) -> Invocation {
    if is_cosh_entry(argv0) && matches!(args, [flag] if flag == "--help") {
        return Invocation::Help;
    }
    if is_cosh_entry(argv0) && matches!(args, [flag] if flag == "--version") {
        return Invocation::Version;
    }
    if let Some(invocation) = public_headless::plan(argv0, args) {
        return invocation;
    }
    if args.first().and_then(|arg| arg.to_str())
        == Some(crate::diagnostics::health::runtime::PRIVATE_HEALTH_WORKER_FLAG)
    {
        return if args.len() == 1 {
            Invocation::HealthWorker
        } else {
            Invocation::UsageError("private health worker does not accept arguments")
        };
    }
    if args.first().and_then(|arg| arg.to_str())
        == Some(crate::runtime::login::invitation::WORKER_FLAG)
    {
        return if args.len() == 1 {
            Invocation::LoginInvitationWorker
        } else {
            Invocation::UsageError("private login invitation worker does not accept arguments")
        };
    }
    if args.first().and_then(|arg| arg.to_str()) == Some(crate::runtime::login::editor::EDITOR_FLAG)
    {
        return if args.len() == 3
            && args[1].to_str() == Some("3")
            && args[2] == OsStr::new(crate::runtime::login::editor::TEMP_PATH)
        {
            Invocation::LoginEditor
        } else {
            Invocation::UsageError("invalid private login editor invocation")
        };
    }
    if args.first().and_then(|arg| arg.to_str()) == Some(crate::runtime::login::probe::WORKER_FLAG)
    {
        return if args.len() == 1 {
            Invocation::LoginShellPlanWorker
        } else {
            Invocation::UsageError("private login shell query does not accept arguments")
        };
    }
    if args.first().and_then(|arg| arg.to_str())
        == Some(crate::runtime::login::guide_protocol::WORKER_FLAG)
    {
        return match args.get(1).and_then(|arg| arg.to_str()) {
            Some(path) if args.len() == 2 => Invocation::LoginGuideWorker(path.to_string()),
            _ => Invocation::UsageError("private login guide worker requires a request path"),
        };
    }
    if args.first().and_then(|arg| arg.to_str()) == Some("--__cosh-login-lifecycle-v1") {
        return Invocation::LoginLifecycle(args[1..].to_vec());
    }
    if args.first().and_then(|arg| arg.to_str()) == Some("raw") {
        return raw::classify_raw_invocation(
            argv0,
            &args[1..],
            stdin_tty && stdout_tty && stderr_tty,
        );
    }

    if args.first().and_then(|arg| arg.to_str()) == Some("shell-integration") {
        return match (args.get(1).and_then(|arg| arg.to_str()), args.len()) {
            (Some("compat"), 2) => Invocation::ShellIntegration("compat"),
            (Some("advise"), 2) => Invocation::ShellIntegration("advise"),
            (Some("--__compat-worker-v2"), 2) => {
                Invocation::ShellIntegration("--__compat-worker-v2")
            }
            _ => Invocation::UsageError("usage: cosh shell-integration compat|advise"),
        };
    }
    if args.first().and_then(|arg| arg.to_str()) == Some("login") {
        return Invocation::Login(args[1..].to_vec());
    }
    if args.first().and_then(|arg| arg.to_str()) == Some("health") {
        return Invocation::Health(args[1..].to_vec());
    }
    if args.first().and_then(|arg| arg.to_str()) == Some("guide") {
        return Invocation::Guide(args[1..].to_vec());
    }

    let mut entry = TuiEntry {
        login_argv0: login_argv0(argv0),
        ..Default::default()
    };
    entry.launch_options.login = entry.login_argv0;
    let mut kept: Vec<OsString> = Vec::new();
    let mut shell_override: Option<OsString> = None;
    let mut isolated = false;
    let mut idx = 0;
    while idx < args.len() {
        let arg = &args[idx];
        match arg.to_str() {
            Some("--isolated") => {
                isolated = true;
                entry.launch_options.isolated = true;
                idx += 1;
            }
            Some(text) if TUI_STANDALONE_FLAGS.contains(&text) => {
                entry.launch_options.login = true;
                kept.push(arg.clone());
                idx += 1;
            }
            Some("--shell")
                if args
                    .get(idx + 1)
                    .and_then(|value| value.to_str())
                    .is_some_and(|value| !value.is_empty() && !value.starts_with('-')) =>
            {
                entry
                    .shell_kind
                    .get_or_insert_with(|| parse_raw_shell(&args[idx + 1].to_string_lossy()));
                shell_override = Some(args[idx + 1].clone());
                idx += 2;
            }
            Some(text)
                if text.starts_with("--shell=")
                    && !text["--shell=".len()..].is_empty()
                    && !text["--shell=".len()..].starts_with('-') =>
            {
                entry
                    .shell_kind
                    .get_or_insert_with(|| parse_raw_shell(&text["--shell=".len()..]));
                shell_override = Some(OsString::from(&text["--shell=".len()..]));
                idx += 1;
            }
            Some("--context") => {
                if let Err(error) =
                    parse_failure_context(&mut entry.launch_options, args.get(idx + 1))
                {
                    return Invocation::UsageError(error);
                }
                idx += 2;
            }
            Some("--ask") => {
                if let Err(error) =
                    parse_initial_question(&mut entry.launch_options, args.get(idx + 1))
                {
                    return Invocation::UsageError(error);
                }
                idx += 2;
            }
            Some("--resume") => {
                if entry.launch_options.initial_question.is_some() {
                    return Invocation::UsageError("--ask cannot be combined with --resume");
                }
                entry.launch_options.resume = Some(ResumeLaunch::Picker);
                kept.push(arg.clone());
                idx += 1;
                if args
                    .get(idx)
                    .and_then(|value| value.to_str())
                    .is_some_and(|value| !value.starts_with('-'))
                {
                    entry.launch_options.resume = Some(ResumeLaunch::Session(
                        args[idx].to_string_lossy().into_owned(),
                    ));
                    kept.push(args[idx].clone());
                    idx += 1;
                }
            }
            Some(text) if text.starts_with("--resume=") => {
                if entry.launch_options.initial_question.is_some() {
                    return Invocation::UsageError("--ask cannot be combined with --resume");
                }
                let value = &text["--resume=".len()..];
                entry.launch_options.resume = Some(if value.is_empty() {
                    ResumeLaunch::Picker
                } else {
                    ResumeLaunch::Session(value.to_string())
                });
                kept.push(arg.clone());
                idx += 1;
            }
            _ => {
                if entry.launch_options.initial_question.is_some()
                    || entry.launch_options.failure_context.is_some()
                {
                    return Invocation::UsageError("--ask cannot be combined with shell arguments");
                }
                // First non-cosh token (including a `--shell` without a
                // usable value): the rest of argv belongs to the inner shell
                // byte-for-byte (no reordering, no interpretation).
                let mut rest = kept;
                rest.extend(args[idx..].iter().cloned());
                return Invocation::ExecShell(ExecPlan {
                    origin: ExecOrigin::Primary,
                    shell_override,
                    arg0: argv0.to_os_string(),
                    args: rest,
                    isolated,
                });
            }
        }
    }

    if entry.launch_options.failure_context.is_some()
        && entry.launch_options.initial_question.is_none()
    {
        return Invocation::UsageError("--context requires --ask");
    }
    if entry.launch_options.initial_question.is_some() && !(stdin_tty && stdout_tty && stderr_tty) {
        return Invocation::UsageError("--ask requires an interactive terminal");
    }
    if stdin_tty && stdout_tty && stderr_tty {
        Invocation::Tui(entry)
    } else {
        Invocation::ExecShell(ExecPlan {
            origin: ExecOrigin::Primary,
            shell_override,
            arg0: argv0.to_os_string(),
            args: kept,
            isolated,
        })
    }
}

fn parse_failure_context(
    options: &mut LaunchOptions,
    value: Option<&OsString>,
) -> Result<(), &'static str> {
    if options.failure_context.is_some() || options.resume.is_some() {
        return Err("--context requires one --ask invocation");
    }
    let id = value
        .and_then(|value| value.to_str())
        .filter(|id| crate::config::guide::valid_context_id(id))
        .ok_or("--context requires a valid event ID")?;
    options.failure_context = Some(id.to_string());
    Ok(())
}

fn parse_initial_question(
    options: &mut LaunchOptions,
    value: Option<&OsString>,
) -> Result<(), &'static str> {
    if options.resume.is_some() {
        return Err("--ask cannot be combined with --resume");
    }
    if options.initial_question.is_some() {
        return Err("--ask may only be specified once");
    }
    let question = value
        .and_then(|value| value.to_str())
        .filter(|value| !value.trim().is_empty())
        .ok_or("--ask requires a non-empty question")?;
    options.initial_question = Some(question.to_string());
    Ok(())
}

#[cfg(test)]
#[path = "invocation/help_tests.rs"]
mod help_tests;

#[cfg(test)]
#[path = "invocation/version_tests.rs"]
mod version_tests;

#[cfg(test)]
#[path = "invocation/classify_tests.rs"]
mod classify_tests;

#[cfg(test)]
#[path = "invocation_tests.rs"]
mod invocation_tests;
