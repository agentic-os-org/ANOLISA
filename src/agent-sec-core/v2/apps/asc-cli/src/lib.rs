//! Command parsing and input preparation, separate from transport and rendering.

pub mod capabilities;
mod commands;
mod context;
pub mod output;
pub mod sandbox;

use std::ffi::{OsStr, OsString};
use std::os::unix::ffi::OsStrExt as _;
use std::path::{Path, PathBuf};
use std::time::Duration;

use asc_daemon_protocol::DaemonRequest;
use asc_foundation_types::{DAEMON_SOCKET_ENV, daemon_socket_path_from_env};
use clap::Parser;
use commands::Command;
pub use commands::{
    CapabilitiesCommand, DefaultPolicy, EventsCommand, EventsRunError, EventsTransport,
    IntentFailure, KeyCommand, LocalCommand, PiiOutputFormat, PromptScanPlan, ScanPromptInputError,
    SkillScoreCommand,
};

/// Parsed invocation for one CLI command.
#[derive(Debug)]
pub struct Cli {
    /// Absolute endpoint of an already-running daemon; absent for local commands.
    socket: Option<PathBuf>,
    timeout_ms: u32,
    command: Command,
    context: asc_observability::Context,
}

/// How a parsed invocation reaches its result.
#[derive(Debug)]
pub enum Plan<'a> {
    /// Run a program locally with Landlock.
    #[cfg(target_os = "linux")]
    Landlock(&'a commands::landlock::LandlockRun),
    /// Run a direct sandbox or the internal host authorization handoff.
    Sandbox(&'a sandbox::SandboxCommand),
    /// Approved local operation without any daemon involvement.
    Local(LocalCommand<'a>),
    /// Rendered from the embedded default policy without any daemon involvement.
    PolicyDefault(&'a DefaultPolicy),
    /// Generate the observability record schema without a daemon endpoint.
    ObservabilitySchema,
    /// Run the assessment without a daemon or shared telemetry runtime.
    SkillScore(&'a SkillScoreCommand),
    /// Sent to the daemon listening on `socket`.
    Daemon {
        /// Resolved absolute endpoint of the running daemon.
        socket: &'a Path,
    },
}

#[derive(Debug, Parser)]
#[command(
    name = "agent-sec-cli",
    version,
    disable_version_flag = true,
    about = "Manage Policy, Scope and Binding through asc-daemon"
)]
struct Arguments {
    /// Show version and exit (`-v`, as in V1; there is no `-V`).
    #[arg(short = 'v', long, action = clap::ArgAction::Version)]
    version: (),
    /// Absolute endpoint; otherwise `AGENT_SEC_DAEMON_SOCKET` or the system default.
    #[arg(long, global = true)]
    socket: Option<PathBuf>,
    /// Total connect/write/read deadline in milliseconds; requests are never retried.
    /// When omitted, the default depends on the command (see [`Cli::timeout`]).
    #[arg(long, global = true, value_parser = clap::value_parser!(u32).range(1..))]
    timeout_ms: Option<u32>,
    /// Version 1 W3C traceparent/tracestate/baggage JSON carrier.
    #[arg(long, global = true)]
    otel_context: Option<String>,
    #[command(subcommand)]
    command: Command,
}

impl Cli {
    /// Parses argv including its executable name, preserving OS-native file paths.
    ///
    /// # Errors
    /// Returns clap help/version outcomes or usage errors; never connects to a daemon.
    pub fn parse_from<I, T>(arguments: I) -> Result<Self, clap::Error>
    where
        I: IntoIterator<Item = T>,
        T: Into<OsString> + Clone,
    {
        let socket_env = std::env::var_os(DAEMON_SOCKET_ENV);
        Self::parse_from_with_socket_env(arguments, socket_env.as_deref())
    }

    fn parse_from_with_socket_env<I, T>(
        arguments: I,
        socket_env: Option<&OsStr>,
    ) -> Result<Self, clap::Error>
    where
        I: IntoIterator<Item = T>,
        T: Into<OsString> + Clone,
    {
        let mut argv: Vec<OsString> = arguments.into_iter().map(Into::into).collect();
        let trace_context_input = context::extract_trace_context_input(&mut argv)?;
        // V1 validates bootstrap context before help/command parsing.
        context::parse(None, trace_context_input.as_deref())?;
        let arguments = Arguments::try_parse_from(&argv)?;
        if arguments.command.skill_score().is_some() {
            for (option, present) in [
                ("--socket", arguments.socket.is_some()),
                ("--timeout-ms", arguments.timeout_ms.is_some()),
                ("--otel-context", arguments.otel_context.is_some()),
                ("--trace-context", trace_context_input.is_some()),
            ] {
                if present {
                    return Err(clap::Error::raw(
                        clap::error::ErrorKind::ArgumentConflict,
                        format!("{option} is not supported by local skillsec score commands"),
                    ));
                }
            }
        }
        // Clap propagates global values across subcommands using last-wins.
        // Scan text/code accept hyphen values, so their next token is data even
        // when it happens to spell a global option.
        for option in ["--socket", "--timeout-ms", "--otel-context"] {
            let mut tokens = argv.iter().skip(1);
            let mut count = 0;
            while let Some(argument) = tokens.next() {
                if argument == "--" {
                    break;
                }
                if argument == "--text" || argument == "--code" || argument == "--task" {
                    tokens.next();
                } else if argument.as_bytes().split(|byte| *byte == b'=').next()
                    == Some(option.as_bytes())
                {
                    count += 1;
                }
            }
            if count > 1 {
                return Err(clap::Error::raw(
                    clap::error::ErrorKind::ArgumentConflict,
                    format!("{option} may be specified only once"),
                ));
            }
        }
        let socket = match arguments.command.local() {
            // A local command must stay usable on hosts that never deploy a
            // daemon, so an absent or malformed endpoint is not an error here.
            Some(_) => None,
            None if arguments.command.is_observability_schema()
                || arguments.command.policy_default().is_some()
                || arguments.command.skill_score().is_some()
                || arguments.command.is_landlock()
                || arguments
                    .command
                    .sandbox()
                    .is_some_and(|command| !command.requires_daemon()) =>
            {
                None
            }
            None => Some(resolve_socket(arguments.socket, socket_env)?),
        };
        Ok(Self {
            socket,
            timeout_ms: arguments
                .timeout_ms
                .unwrap_or(if arguments.command.is_scan_prompt() {
                    120_000
                } else if arguments.command.is_llm_code_scan() {
                    u32::try_from(asc_model_client::MAX_CODE_SCAN_BUDGET.as_millis())
                        .unwrap_or(u32::MAX)
                } else if arguments.command.is_intent() {
                    45_000
                } else if arguments.command.is_skill_sec()
                    || arguments.command.gateway().is_some()
                    || arguments.command.inject_credential().is_some()
                {
                    60_000
                } else {
                    5_000
                }),
            context: context::parse(
                arguments.otel_context.as_deref(),
                trace_context_input.as_deref(),
            )?,
            command: arguments.command,
        })
    }

    /// Returns the daemon endpoint, or `None` for a locally rendered command.
    pub fn socket(&self) -> Option<&Path> {
        self.socket.as_deref()
    }

    /// Reports whether this invocation runs locally or against the daemon.
    pub fn plan(&self) -> Plan<'_> {
        #[cfg(target_os = "linux")]
        if let Some(command) = self.command.landlock() {
            return Plan::Landlock(command);
        }
        if let Some(command) = self.command.sandbox() {
            return Plan::Sandbox(command);
        }
        if let Some(command) = self.command.skill_score() {
            return Plan::SkillScore(command);
        }
        if self.command.is_observability_schema() {
            return Plan::ObservabilitySchema;
        }
        if let Some(command) = self.command.policy_default() {
            return Plan::PolicyDefault(command);
        }
        match (self.command.local(), self.socket.as_deref()) {
            (Some(command), _) => Plan::Local(command),
            (None, Some(socket)) => Plan::Daemon { socket },
            // Parsing rejects a daemon command without an endpoint, so the
            // remaining combination cannot be constructed.
            (None, None) => unreachable!("daemon commands always carry an endpoint"),
        }
    }

    /// Full context selected at ingress; business commands do not receive it.
    pub fn context(&self) -> asc_observability::Context {
        self.context.clone()
    }

    /// Returns the single call deadline duration.
    ///
    /// Defaults are resolved per command at parse time: prompt scans wait
    /// for a model-backed layer whose inference can take tens of seconds
    /// (the daemon budgets 35 s for a prompt-scan dispatch, and the V1 CLI
    /// had no timeout at all), Skill Ledger calls may run signature tooling
    /// that outlasts an interactive exchange, and every other command keeps
    /// the 5 s interactive default.
    pub fn timeout(&self) -> Duration {
        Duration::from_millis(u64::from(self.timeout_ms))
    }

    /// Executes intent collection, daemon calls and candidate rendering, when selected.
    ///
    /// # Errors
    /// Returns redacted input, transport, candidate validation or output failures.
    pub fn run_intent(&self, socket: &Path) -> Option<Result<u8, IntentFailure>> {
        self.command.run_intent(socket, self.timeout())
    }

    /// Executes paged observability queries or an interactive review, when selected.
    ///
    /// # Errors
    /// Returns input, daemon, terminal, or output failures without local-store fallback.
    pub fn run_observability_query(&self, socket: &std::path::Path) -> Option<std::io::Result<u8>> {
        self.command.run_observability_query(socket, self.timeout())
    }

    /// Delegates to the selected command to construct a typed daemon request.
    ///
    /// Scan-prompt invocations may carry several requests (a batch file or
    /// one per conversation payload); [`Cli::prompt_scan_run`] is the
    /// scan-prompt entry point, and this method serves the single-request
    /// commands.
    ///
    /// # Errors
    /// Returns a file read, template decode, or request encoding error.
    pub fn request(&self) -> Result<DaemonRequest, InputError> {
        let mut request = self.command.request()?;
        if self.command.is_skill_sec() {
            // The dispatcher clamps the method budget to 120 s either way.
            request.params["timeoutMs"] = serde_json::json!(self.timeout_ms.min(120_000));
        }
        Ok(request)
    }

    /// Whether this invocation uses the Skill Ledger business output projection.
    pub const fn is_skill_sec(&self) -> bool {
        self.command.is_skill_sec()
    }

    /// Adds caller-owned cleanup results to an already validated successful business result.
    /// Changed findings are retained; local failures do not undo the committed certification.
    pub fn after_success(&self, request: &DaemonRequest, output: &mut serde_json::Value) {
        self.command.after_success(request, output);
    }

    /// Resolves a scan-prompt invocation into its requests and warnings.
    ///
    /// # Errors
    /// Returns input-collection failures (empty stdin, malformed JSON
    /// payload, missing input file) before any daemon traffic.
    pub fn prompt_scan_run(&self) -> Result<PromptScanPlan, InputError> {
        self.command.prompt_scan_run()
    }

    /// Whether this invocation uses the V1-compatible observability-record projection.
    pub const fn is_observability_record(&self) -> bool {
        self.command.is_observability_record()
    }

    /// Whether this invocation uses the V1-compatible scan-code projection.
    pub const fn is_scan_code(&self) -> bool {
        self.command.is_scan_code()
    }

    /// Selected PII presentation, or `None` for another command.
    pub const fn pii_format(&self) -> Option<PiiOutputFormat> {
        self.command.pii_format()
    }

    /// Whether this invocation uses the prompt-scan projection.
    pub const fn is_scan_prompt(&self) -> bool {
        self.command.is_scan_prompt()
    }

    /// Runs a secret-gateway command, or returns `None` for another command.
    ///
    /// # Errors
    /// Returns daemon transport or output failures.
    pub fn run_gateway(
        &self,
        socket: &Path,
        stdout: &mut impl std::io::Write,
        stderr: &mut impl std::io::Write,
    ) -> Option<std::io::Result<u8>> {
        self.command
            .gateway()
            .map(|command| command.run(socket, self.timeout(), stdout, stderr))
    }

    /// Runs one-step credential injection, or returns `None` for another command.
    ///
    /// # Errors
    /// Returns file, daemon transport or output failures.
    pub fn run_inject_credential(
        &self,
        socket: &Path,
        stdout: &mut impl std::io::Write,
        stderr: &mut impl std::io::Write,
    ) -> Option<std::io::Result<u8>> {
        self.command
            .inject_credential()
            .map(|command| command.run(socket, self.timeout(), stdout, stderr))
    }

    /// The events query command, or `None` for another command.
    pub const fn events(&self) -> Option<&EventsCommand> {
        self.command.events()
    }
}

/// Daemon endpoint used when neither `--socket` nor the environment names one.
pub(crate) const DEFAULT_SOCKET: &str = "/run/agent-sec-core/daemon.sock";

/// Resolves the daemon endpoint from the option, then the environment.
fn resolve_socket(
    option: Option<PathBuf>,
    socket_env: Option<&OsStr>,
) -> Result<PathBuf, clap::Error> {
    let socket = match option {
        Some(socket) => socket,
        None => daemon_socket_path_from_env(
            socket_env
                .filter(|path| !path.is_empty())
                .or(Some(OsStr::new(DEFAULT_SOCKET))),
        )
        .map_err(|error| {
            clap::Error::raw(clap::error::ErrorKind::ValueValidation, error.to_string())
        })?,
    };
    if socket.is_absolute() {
        Ok(socket)
    } else {
        Err(clap::Error::raw(
            clap::error::ErrorKind::ValueValidation,
            "--socket must be an absolute path",
        ))
    }
}

/// Local input failures, reported as execution failures rather than daemon errors.
///
/// Shared variants cover routing and the authoring commands; each command
/// family that needs family-specific wording owns its own error type and is
/// wrapped here, keeping this enum the single exit-path contract.
#[derive(Debug, thiserror::Error)]
pub enum InputError {
    /// Local PII file or stdin access failed.
    #[error("cannot read PII input: {0}")]
    PiiRead(#[source] std::io::Error),
    /// Malformed UTF-8 is never silently repaired.
    #[error("PII input must be valid UTF-8")]
    PiiUtf8,
    /// Untruncated input cannot fit the daemon transport.
    #[error("PII input exceeds the 4 MiB business frame limit")]
    PiiTooLarge,
    /// Invalid `SkillSec` business input.
    #[error("SkillSec input: {0}")]
    SkillSec(String),
    /// Invalid `events` query input; the message is user-facing wording.
    #[error("Error: {0}")]
    Events(String),
    /// Analyze retains its structured bad-input result.
    #[error("{message}")]
    AnalyzeInput {
        /// Stable consumer error code.
        code: &'static str,
        /// Bounded public explanation.
        message: &'static str,
    },
    /// V1-compatible observability input validation failure.
    #[error("Error: {0}")]
    Observability(String),
    /// The V1-compatible scan-code command received no non-whitespace source.
    #[error(
        "Error: a code source is required (use --code '<source>', --code-file <path>, or --stdin)"
    )]
    EmptyCode,
    /// The scan-code source file or stdin could not be read.
    #[error("cannot read scan-code input: {0}")]
    CodeRead(#[source] std::io::Error),
    /// The scan-code source file or stdin is not valid UTF-8.
    #[error("scan-code input must be valid UTF-8")]
    CodeUtf8,
    /// The scan-code source file or stdin exceeds the daemon business frame.
    #[error("scan-code input exceeds the 4 MiB business frame limit")]
    CodeTooLarge,
    /// `--code` was combined with a second source channel.
    #[error("Error: --code cannot be combined with --code-file or --stdin")]
    CodeSourceConflict,
    /// The scan-code engine mode is neither `regex` nor `llm`.
    #[error("Error: Invalid mode '{0}'. Choose from: regex, llm")]
    InvalidCodeMode(String),
    /// Policy template file access failed.
    #[error("cannot read Policy template: {0}")]
    Read(#[from] std::io::Error),
    /// Bound input before parsing or constructing a request.
    #[error("Policy template exceeds the 4194304-byte input limit")]
    TooLarge,
    /// Cedar text is passed through verbatim and never lossily repaired.
    #[error("Cedar Policy source must be valid UTF-8")]
    PolicyUtf8,
    /// A JSON source names its own schema, so the flags would be silently ignored.
    #[error("--schema-id and --schema-revision require --language cedar")]
    SchemaWithJson,
    /// A Cedar policy specified a schema this CLI does not support.
    #[error(transparent)]
    CedarSchema(#[from] asc_policy_cedar::CedarError),
    /// Invalid authoring JSON or request serialization.
    #[error("invalid Policy request input: {0}")]
    Json(#[from] serde_json::Error),
    /// A locally rendered command was asked for a daemon request.
    #[error("this command is rendered locally and sends no daemon request")]
    LocalCommand,
    /// The scan-prompt command builds its request batch (and reads stdin)
    /// through [`Cli::prompt_scan_run`], not the single-request path.
    #[error("scan-prompt requests are resolved through prompt_scan_run")]
    PromptScanBatch,
    /// The events command paginates its own requests through the events
    /// transport loop, not the single-request path.
    #[error("events requests are resolved through the events transport loop")]
    EventsBatch,
    /// Invalid secret-gateway input.
    #[error("gateway: {0}")]
    Gateway(String),
    /// The intent command collects inputs and handles interaction through
    /// [`Cli::run_intent`], not the single-request path.
    #[error("intent proposals are resolved through run_intent")]
    IntentProposal,
    /// A scan-prompt input failure; that command owns its variants and
    /// wording, mirroring V1's scan-specific messages.
    #[error(transparent)]
    ScanPrompt(#[from] ScanPromptInputError),
}

impl InputError {
    /// Whether the message already reads as a terminal usage error, so the
    /// binary prints it verbatim instead of behind the `agent-sec-cli:`
    /// prefix. The scan commands own their hints this way, mirroring V1.
    #[must_use]
    pub const fn is_usage_hint(&self) -> bool {
        match self {
            Self::EmptyCode
            | Self::Events(_)
            | Self::CodeSourceConflict
            | Self::InvalidCodeMode(_) => true,
            Self::ScanPrompt(error) => error.is_usage_hint(),
            Self::PiiRead(_)
            | Self::Observability(_)
            | Self::PiiUtf8
            | Self::PiiTooLarge
            | Self::CodeRead(_)
            | Self::CodeUtf8
            | Self::CodeTooLarge
            | Self::SkillSec(_)
            | Self::AnalyzeInput { .. }
            | Self::Read(_)
            | Self::TooLarge
            | Self::PolicyUtf8
            | Self::SchemaWithJson
            | Self::CedarSchema(_)
            | Self::Json(_)
            | Self::LocalCommand
            | Self::PromptScanBatch
            | Self::EventsBatch
            | Self::Gateway(_)
            | Self::IntentProposal => false,
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sandbox_hook_keeps_socket_while_score_remains_local() {
        let hook = Cli::parse_from_with_socket_env(
            [
                "agent-sec-cli",
                "--socket",
                "/run/hook.sock",
                "sandbox",
                "hook",
                "prepare",
                "--permissions",
                "permissions.json",
            ],
            None,
        )
        .unwrap();
        assert_eq!(hook.socket(), Some(Path::new("/run/hook.sock")));
        assert!(matches!(
            hook.plan(),
            Plan::Sandbox(sandbox::SandboxCommand::Hook(_))
        ));

        let score = Cli::parse_from_with_socket_env(
            ["agent-sec-cli", "skillsec", "score", "plan", "skill"],
            Some(OsStr::new("relative-invalid-socket")),
        )
        .unwrap();
        assert!(score.socket().is_none());
        assert!(matches!(score.plan(), Plan::SkillScore(_)));
    }

    #[test]
    fn sandbox_never_resolves_a_daemon_and_preserves_target_options() {
        let cli = Cli::parse_from_with_socket_env(
            [
                "agent-sec-cli",
                "--socket",
                "/unused",
                "sandbox",
                "run",
                "--permissions",
                "permissions.json",
                "--",
                "python3",
                "a b.py",
                "--socket",
                "one",
                "--socket",
                "two",
                "--timeout-ms",
                "invalid",
            ],
            Some(OsStr::new("relative")),
        )
        .unwrap();
        assert!(cli.socket().is_none());
        assert!(matches!(cli.request(), Err(InputError::LocalCommand)));
        let Plan::Sandbox(sandbox::SandboxCommand::Run(command)) = cli.plan() else {
            panic!("local sandbox plan");
        };
        assert_eq!(
            command.command,
            [
                "python3",
                "a b.py",
                "--socket",
                "one",
                "--socket",
                "two",
                "--timeout-ms",
                "invalid",
            ]
        );
    }

    #[test]
    fn sandbox_requires_permissions_and_an_explicit_command_boundary() {
        for args in [
            vec!["agent-sec-cli", "sandbox", "run", "--", "true"],
            vec!["agent-sec-cli", "sandbox", "run", "--permissions", "p.json"],
            vec![
                "agent-sec-cli",
                "sandbox",
                "run",
                "--permissions",
                "p.json",
                "true",
            ],
        ] {
            assert!(Cli::parse_from_with_socket_env(args, None).is_err());
        }
    }

    #[test]
    fn scanner_hyphen_values_are_data_but_duplicate_global_options_fail() {
        for (command, input) in [("scan-pii", "--text"), ("scan-code", "--code")] {
            for literal in ["--socket", "--timeout-ms", "--socket=/literal"] {
                let cli = Cli::parse_from_with_socket_env(
                    [
                        "agent-sec-cli",
                        "--socket",
                        "/run/asc.sock",
                        command,
                        input,
                        literal,
                    ],
                    None,
                )
                .unwrap();
                let key = if command == "scan-pii" {
                    "text"
                } else {
                    "code"
                };
                assert_eq!(cli.request().unwrap().params[key], literal);
            }
        }
        let error = Cli::parse_from_with_socket_env(
            [
                "agent-sec-cli",
                "--socket",
                "/run/one.sock",
                "scan-pii",
                "--text",
                "",
                "--socket",
                "/run/two.sock",
            ],
            None,
        )
        .unwrap_err();
        assert_eq!(error.kind(), clap::error::ErrorKind::ArgumentConflict);
    }

    #[test]
    fn intent_task_is_data_and_timeout_is_command_specific() {
        for literal in ["--socket", "--timeout-ms", "--socket=/literal"] {
            let cli = Cli::parse_from_with_socket_env(
                [
                    "agent-sec-cli",
                    "--socket",
                    "/run/test.sock",
                    "intent",
                    "propose",
                    "--task",
                    literal,
                ],
                None,
            )
            .unwrap();
            assert_eq!(cli.timeout(), Duration::from_secs(45));
            assert!(matches!(cli.request(), Err(InputError::IntentProposal)));
        }
        for ttl in ["0", "1801"] {
            assert!(
                Cli::parse_from_with_socket_env(
                    [
                        "agent-sec-cli",
                        "intent",
                        "propose",
                        "--task",
                        "read",
                        "--ttl",
                        ttl
                    ],
                    None
                )
                .is_err()
            );
        }
        let cli = Cli::parse_from_with_socket_env(
            [
                "agent-sec-cli",
                "intent",
                "propose",
                "--task",
                "read",
                "--timeout-ms",
                "1",
            ],
            None,
        )
        .unwrap();
        assert_eq!(cli.timeout(), Duration::from_millis(1));
    }

    #[test]
    fn llm_code_scan_uses_the_model_compatible_default_deadline() {
        let cli = Cli::parse_from_with_socket_env(
            [
                "agent-sec-cli",
                "--socket",
                "/run/asc.sock",
                "scan-code",
                "--code",
                "echo hello",
                "--mode",
                "llm",
            ],
            None,
        )
        .expect("LLM scan parses");
        assert_eq!(cli.timeout(), asc_model_client::MAX_CODE_SCAN_BUDGET);
    }

    #[test]
    fn explicit_local_timeout_is_not_capped_by_the_v1_envelope_limit() {
        for (literal, millis) in [
            ("300001", 300_001),
            ("600000", 600_000),
            ("4294967295", 4_294_967_295),
        ] {
            let cli = Cli::parse_from_with_socket_env(
                [
                    "agent-sec-cli",
                    "--socket",
                    "/run/asc.sock",
                    "--timeout-ms",
                    literal,
                    "events",
                    "--count",
                ],
                None,
            )
            .unwrap_or_else(|error| panic!("--timeout-ms {literal} must parse: {error}"));
            assert_eq!(cli.timeout(), Duration::from_millis(millis));
        }
        assert!(
            Cli::parse_from_with_socket_env(
                [
                    "agent-sec-cli",
                    "--socket",
                    "/run/asc.sock",
                    "--timeout-ms",
                    "4294967296",
                    "events",
                    "--count",
                ],
                None,
            )
            .is_err()
        );
    }

    #[test]
    fn environment_socket_is_used_when_the_option_is_omitted() {
        let cli = Cli::parse_from_with_socket_env(
            ["agent-sec-cli", "scan-code", "--code", "echo hello"],
            Some(OsStr::new("/run/custom/daemon.sock")),
        )
        .expect("deployment endpoint parses");
        assert_eq!(cli.socket(), Some(Path::new("/run/custom/daemon.sock")));
        assert!(matches!(cli.plan(), Plan::Daemon { .. }));
    }

    #[test]
    fn explicit_socket_overrides_the_environment_socket() {
        let cli = Cli::parse_from_with_socket_env(
            [
                "agent-sec-cli",
                "--socket",
                "/run/explicit.sock",
                "scan-code",
                "--code",
                "echo hello",
            ],
            Some(OsStr::new("/run/agent-sec-core/daemon.sock")),
        )
        .expect("explicit endpoint parses");
        assert_eq!(cli.socket(), Some(Path::new("/run/explicit.sock")));
    }

    #[test]
    fn relative_environment_socket_is_a_usage_error() {
        let error = Cli::parse_from_with_socket_env(
            ["agent-sec-cli", "scan-code", "--code", "echo hello"],
            Some(OsStr::new("relative")),
        )
        .expect_err("invalid deployment endpoint must fail before connecting");
        assert_eq!(error.kind(), clap::error::ErrorKind::ValueValidation);
    }

    #[test]
    fn absent_or_empty_environment_socket_uses_system_default() {
        for socket_env in [None, Some(OsStr::new(""))] {
            let cli = Cli::parse_from_with_socket_env(
                ["agent-sec-cli", "scan-code", "--code", "echo hello"],
                socket_env,
            )
            .expect("system endpoint parses");
            assert_eq!(
                cli.socket(),
                Some(Path::new("/run/agent-sec-core/daemon.sock"))
            );
        }
    }

    #[test]
    fn approved_local_commands_parse_without_any_deployment_endpoint() {
        for socket_env in [None, Some(OsStr::new("relative")), Some(OsStr::new(""))] {
            for arguments in [
                vec!["agent-sec-cli", "capabilities"],
                vec![
                    "agent-sec-cli",
                    "key",
                    "generate-fake",
                    "--real-token-file",
                    "/missing-real",
                    "--output",
                    "/missing-fake",
                ],
            ] {
                let cli = Cli::parse_from_with_socket_env(arguments, socket_env)
                    .expect("approved local commands never need a daemon");
                assert_eq!(cli.socket(), None);
                assert!(matches!(cli.plan(), Plan::Local(_)));
                assert!(matches!(cli.request(), Err(InputError::LocalCommand)));
            }
        }
    }
}
