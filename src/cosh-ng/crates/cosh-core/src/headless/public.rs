use std::io::IsTerminal;
use std::sync::atomic::Ordering;
use std::sync::Arc;
use std::time::Duration;

use serde::Serialize;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, BufReader};

use crate::cli::{CliArgs, ExecutionProfile, PublicExec, PublicFileTools, PublicOutput};
use crate::config::CoreConfig;
use crate::core::public::PublicHeadlessRuntime;
use crate::core::{AgentTurnOutcome, CoshCore};
use crate::extension::{RuntimeGeneration, RuntimeSnapshot};
use crate::protocol::{ecs_trial::TrialIntent, EcsTrialContext};
use crate::provider::{DispatchState, ProviderFailure, ProviderFailureKind};
use crate::tool::mcp::SelectedMcpSessions;
use crate::tool::{SessionWorkspace, ToolRegistry, WorkspaceStartupPolicy};

use super::trial;

const MAX_INPUT_BYTES: usize = 1024 * 1024;
const MAX_OUTPUT_BYTES: usize = 1024 * 1024;
const MCP_CLEANUP_TIMEOUT: Duration = Duration::from_millis(500);
mod mock;
mod output;
pub(crate) mod stream;

#[derive(Default)]
struct Cancellation {
    #[cfg(unix)]
    signals: Option<(tokio::signal::unix::Signal, tokio::signal::unix::Signal)>,
}

impl Cancellation {
    fn register() -> std::io::Result<Self> {
        #[cfg(unix)]
        {
            use tokio::signal::unix::{signal, SignalKind};
            Ok(Self {
                signals: Some((
                    signal(SignalKind::interrupt())?,
                    signal(SignalKind::terminate())?,
                )),
            })
        }
        #[cfg(not(unix))]
        Ok(Self::default())
    }

    async fn wait(&mut self) {
        #[cfg(unix)]
        if let Some((interrupt, terminate)) = &mut self.signals {
            tokio::select! {
                _ = interrupt.recv() => {},
                _ = terminate.recv() => {},
            }
            return;
        }
        std::future::pending::<()>().await;
    }
}

#[derive(Serialize)]
struct PublicResult {
    schema_version: u32,
    status: &'static str,
    error_code: Option<&'static str>,
    answer: String,
}

pub(crate) async fn run(args: &CliArgs) -> i32 {
    let output = args.output.unwrap_or_default();
    let started = tokio::time::Instant::now();
    let mut cancellation = Cancellation::default();
    let mut stream_writable = true;
    let deadline = validate_args(args).and_then(|()| {
        parse_timeout(
            args.timeout.as_deref(),
            args.file_tools == Some(PublicFileTools::Write) || args.exec == Some(PublicExec::Host),
        )
        .and_then(|timeout| {
            started
                .checked_add(timeout)
                .ok_or_else(|| "timeout exceeds the supported deadline range".to_string())
        })
    });
    let deadline = match deadline {
        Ok(deadline) => deadline,
        Err(error) => {
            return emit_failure(output, "invalid_input", &error, 2, &mut cancellation).await
        }
    };
    let mut mcp_sessions = SelectedMcpSessions::default();
    let result = match Cancellation::register() {
        Ok(registered) => {
            cancellation = registered;
            run_task(
                args,
                deadline,
                &mut cancellation,
                &mut mcp_sessions,
                &mut stream_writable,
            )
            .await
        }
        Err(error) => Err(cancellation_registration_failure(error)),
    };
    let emit = async {
        if output == PublicOutput::Jsonl && !stream_writable {
            return 1;
        }
        match result {
            Ok(answer) => emit_success(output, answer, deadline, &mut cancellation).await,
            Err(failure) => {
                // JSONL has already streamed this text, and JSON keeps one result object.
                if output == PublicOutput::Text && !failure.partial_reply.is_empty() {
                    let partial = PublicResult {
                        schema_version: 1,
                        status: "failed",
                        error_code: Some(failure.code),
                        answer: failure.partial_reply,
                    };
                    let _ = emit_result(output, partial, deadline, &mut cancellation).await;
                }
                emit_failure(
                    output,
                    failure.code,
                    &failure.message,
                    failure.exit_code,
                    &mut cancellation,
                )
                .await
            }
        }
    };
    let cleanup = async {
        if tokio::time::timeout(MCP_CLEANUP_TIMEOUT, mcp_sessions.close())
            .await
            .is_err()
        {
            tracing::warn!("timed out closing MCP sessions");
        }
    };
    let (exit_code, ()) = tokio::join!(emit, cleanup);
    exit_code
}

pub(crate) async fn invalid_stream_input() -> i32 {
    emit_failure(
        PublicOutput::Jsonl,
        "invalid_input",
        "invalid arguments",
        2,
        &mut Cancellation::default(),
    )
    .await
}

fn cancellation_registration_failure(error: std::io::Error) -> Failure {
    Failure::new(
        "runtime_unavailable",
        format!("cannot register task cancellation: {error}"),
        1,
    )
}

async fn run_task(
    args: &CliArgs,
    deadline: tokio::time::Instant,
    cancellation: &mut Cancellation,
    mcp_sessions: &mut SelectedMcpSessions,
    stream_writable: &mut bool,
) -> Result<String, Failure> {
    let file_tools = args.file_tools.unwrap_or_default();
    let prompt = tokio::select! {
        result = read_prompt(args, deadline) => result,
        _ = cancellation.wait() => Err(Failure::new("cancelled", "task cancelled", 1)),
    }?;
    let host_requested = args.exec == Some(PublicExec::Host);
    let load = tokio::task::spawn_blocking(move || {
        let loaded = CoreConfig::load_public_headless()
            .map_err(|error| Failure::new("policy_unavailable", error, 1))?;
        let allow_host_exec = loaded.allow_host_exec && !sandbox_all_shell_requested();
        if host_requested && !allow_host_exec {
            return Err(Failure::new(
                "execution_forbidden",
                "host execution is forbidden by deployment policy",
                1,
            ));
        }
        let audit = cosh_platform::audit::config::load_audit_settings(None)
            .map_err(|error| Failure::new("policy_unavailable", error.to_string(), 1))?;
        let policies = cosh_platform::audit::policy::LoadedPolicy::load_public_headless()
            .map_err(|error| Failure::new("policy_unavailable", error.to_string(), 1))?;
        Ok((loaded, allow_host_exec, audit.settings, policies))
    });
    let (loaded, allow_host_exec, audit_settings, public_policies) = tokio::select! {
        biased;
        _ = cancellation.wait() => return Err(Failure::new("cancelled", "task cancelled", 1)),
        _ = tokio::time::sleep_until(deadline) => return Err(timeout_failure(false)),
        result = load => result.map_err(|_| Failure::new("policy_unavailable", "cannot load Headless startup policy", 1))??,
    };
    let mut config = loaded.config;
    crate::logging::init_logging(&config.logging.effective_level(false));
    config.agent.max_turns = args.max_turns.unwrap_or(12);
    let requires_ecs = crate::needs_auth(&config)
        || config.resolve_provider().auth_source.as_deref() == Some("ecs_identity");
    let project_root =
        workspace_root(args).map_err(|error| Failure::new("workspace_unavailable", error, 1))?;
    let workspace = if file_tools == PublicFileTools::None && args.exec.is_none() {
        SessionWorkspace::new(&project_root)
    } else {
        let workspace_policy = if file_tools == PublicFileTools::None {
            WorkspaceStartupPolicy::AllowUnavailableFileTools
        } else {
            WorkspaceStartupPolicy::RequireConfinement
        };
        SessionWorkspace::try_new(&project_root, workspace_policy)
            .map_err(|error| Failure::new("workspace_unavailable", error, 1))?
    };
    let project_root = workspace.root().to_path_buf();
    let provider =
        mock::create_provider(&config).unwrap_or_else(|| crate::create_provider(&config));
    let mut tools = ToolRegistry::public_headless_files(file_tools);
    if args.exec == Some(PublicExec::Host) {
        tools.register(Box::new(crate::tool::shell::RunCommandTool));
    }
    let mut public_runtime = PublicHeadlessRuntime::new(public_policies, args.max_tool_calls);
    if args.retain_command_output {
        if !public_runtime.allows_task_result_read() {
            return Err(Failure::new(
                "execution_forbidden",
                "deployment policy forbids reading retained command output",
                1,
            ));
        }
        public_runtime.enable_command_output_retention();
    }
    if args.output == Some(PublicOutput::Jsonl) {
        public_runtime = public_runtime.with_progress(stream::Progress::new(deadline));
    }
    if !args.skill.is_empty() {
        let names = args.skill.clone();
        let system_paths = loaded.skill_system_paths;
        let load = tokio::task::spawn_blocking(move || {
            crate::skill::public::load_context(&names, &system_paths)
        });
        let context = tokio::select! {
            biased;
            _ = cancellation.wait() => return Err(Failure::new("cancelled", "task cancelled", 1)),
            result = tokio::time::timeout_at(deadline, load) => match result {
                Ok(Ok(Ok(context))) => context,
                Ok(Ok(Err(message))) => return Err(Failure::new("skill_unavailable", message, 1)),
                Ok(Err(_)) => return Err(Failure::new("skill_unavailable", "cannot load selected Skills", 1)),
                Err(_) => return Err(timeout_failure(false)),
            },
        };
        public_runtime = public_runtime.with_skill_context(context);
    }
    let cleanup = public_runtime.cleanup_status();
    if !args.mcp.is_empty() {
        let startup = crate::tool::mcp::register_selected_tools(
            &mut tools,
            &loaded.mcp.servers,
            &args.mcp,
            &project_root,
            allow_host_exec,
            &cleanup,
            mcp_sessions,
        );
        let result = tokio::select! {
            biased;
            _ = cancellation.wait() => Err(Failure::new("cancelled", "task cancelled", 1)),
            _ = tokio::time::sleep_until(deadline) => Err(timeout_failure(false)),
            result = startup => result.map_err(|(code, message)| Failure::new(code, message, 1)),
        };
        if let Err(failure) = result {
            drop(tools);
            return Err(if cleanup.load(Ordering::SeqCst) {
                Failure::new("cleanup_failed", "MCP process group cleanup failed", 1)
            } else {
                failure
            });
        }
        public_runtime.enable_mcp();
    }
    let enable_task_results = public_runtime.allows_task_result_read()
        && (args.retain_command_output
            || !args.mcp.is_empty()
            || (config.session.compaction.enabled && !tools.names().is_empty()));
    let snapshot = RuntimeSnapshot::bootstrap(
        RuntimeGeneration::healthy(0, "public-headless-v1"),
        Arc::new(tools),
    );
    let session_id = uuid::Uuid::new_v4().to_string();
    let extra_params = config.resolve_provider().extra_params;
    let mut engine = CoshCore::new_public_headless(
        config,
        provider,
        snapshot,
        session_id,
        project_root,
        workspace,
        public_runtime,
        audit_settings,
    );
    if enable_task_results {
        engine.compaction.enable_task_results();
    }
    engine.extra_params = extra_params;
    engine.set_task_deadline(deadline);
    let mut reader = BufReader::new(&b""[..]).lines();
    let mut protocol_sink = std::io::sink();
    let task = async {
        if requires_ecs {
            let context = EcsTrialContext {
                schema_version: 1,
                shell_session_id: engine.session_id.clone(),
                intent: TrialIntent::UserInitiated,
                auto_use_allowed: true,
            };
            match trial::prepare(&mut engine, true, Some(context)).await {
                Ok(trial::Prepared::Trial) => {}
                Ok(_) => {
                    return Err(Failure::new(
                        "auth_required",
                        "the selected provider needs non-interactive credentials",
                        1,
                    ))
                }
                Err(code) => return Err(ecs_auth_failure(code)),
            }
        }
        engine
            .handle_user_message(&prompt, &mut reader, &mut protocol_sink)
            .await
            .map_err(|error| {
                let ecs_failure = engine
                    .trial_identity_provider
                    .as_ref()
                    .and(engine.trial_access.as_ref())
                    .and_then(|access| access.failure());
                turn_failure(engine.public_failure_code(), ecs_failure, error)
            })
    };
    let turn = tokio::select! {
        biased;
        _ = cancellation.wait() => None,
        result = tokio::time::timeout_at(deadline, task) => Some(result),
    };
    let result = match turn {
        Some(Ok(Ok(AgentTurnOutcome::Completed))) => {
            if let Some(code) = engine.public_failure_code() {
                Err(Failure::new(code, "public headless task failed", 1))
            } else {
                Ok(engine
                    .messages
                    .iter()
                    .rev()
                    .find(|message| message.role == "assistant")
                    .map(|message| message.content.as_text())
                    .unwrap_or_default())
            }
        }
        Some(Ok(Ok(AgentTurnOutcome::Cancelled))) => {
            Err(Failure::new("cancelled", "task cancelled", 1))
        }
        Some(Ok(Ok(AgentTurnOutcome::MaxTurns { limit }))) => Err(Failure::new(
            "max_turns",
            format!("agent exceeded max turns ({limit})"),
            1,
        )),
        Some(Ok(Err(mut failure))) => {
            failure.partial_reply = engine.public_partial_reply();
            Err(failure)
        }
        Some(Err(_)) => {
            engine.provider.cancel();
            Err(timeout_failure(engine.public_cleanup_failed()))
        }
        None => {
            engine.provider.cancel();
            Err(Failure::new("cancelled", "task cancelled", 1))
        }
    };
    *stream_writable = engine.public_progress_writable();
    engine.shutdown_extension_runtime().await;
    drop(engine);
    if cleanup.load(Ordering::SeqCst) {
        return Err(Failure::new(
            "cleanup_failed",
            "process group cleanup failed",
            1,
        ));
    }
    result
}

fn turn_failure(
    public_code: Option<&'static str>,
    ecs_failure: Option<ProviderFailure>,
    error: String,
) -> Failure {
    if let Some(failure) = ecs_failure.filter(|failure| {
        failure.dispatch == DispatchState::NotDispatched
            && matches!(
                failure.kind,
                ProviderFailureKind::Identity
                    | ProviderFailureKind::PermissionDenied
                    | ProviderFailureKind::ActivationRequired
            )
    }) {
        return ecs_auth_failure(&failure.code);
    }
    let code = public_code.unwrap_or(if crate::auth::is_auth_error(&error) {
        "auth_required"
    } else {
        "provider_error"
    });
    Failure::new(code, error, 1)
}

fn ecs_auth_failure(code: &str) -> Failure {
    Failure::new(
        "auth_required",
        format!("automatic ECS model access is unavailable: {code}"),
        1,
    )
}

fn validate_args(args: &CliArgs) -> Result<(), String> {
    if !args.headless || args.execution_profile != ExecutionProfile::PublicHeadlessV1 {
        return Err("invalid public headless launch profile".to_string());
    }
    if args.command.is_some()
        || args.model.is_some()
        || args.approval_mode.is_some()
        || args.allowed_tools.is_some()
        || args.tools.is_some()
        || args.bare
        || args.resume.is_some()
        || args.compact
        || args.session_control
        || args.cosh_shell_transport
        || args.registry
        || args.enable_shell_evidence_tool
        || args.output_format.is_some()
        || args.input_format.is_some()
        || args.include_partial_messages
        || args.verbose
    {
        return Err("legacy Core options are not accepted by public headless mode".to_string());
    }
    if args.prompt.is_none() {
        return Err("a prompt or - is required".to_string());
    }
    if args
        .file_tools
        .is_some_and(|mode| mode != PublicFileTools::None)
        && args
            .workspace
            .as_deref()
            .is_none_or(|workspace| workspace.is_empty())
    {
        return Err("--file-tools=read|write requires --workspace PATH".to_string());
    }
    if args.exec == Some(PublicExec::Host)
        && args
            .workspace
            .as_deref()
            .is_none_or(|workspace| workspace.is_empty())
    {
        return Err("--exec=host requires --workspace PATH".to_string());
    }
    Ok(())
}

fn sandbox_all_shell_requested() -> bool {
    std::env::var("AGENT_SEC_COSH_SANDBOX_ALL_SHELL")
        .is_ok_and(|value| matches!(value.trim().to_ascii_lowercase().as_str(), "1" | "true"))
}

fn parse_timeout(value: Option<&str>, writes_files: bool) -> Result<Duration, String> {
    let Some(value) = value else {
        return Ok(Duration::from_secs(if writes_files { 300 } else { 120 }));
    };
    let (number, multiplier) = match value.strip_suffix(['s', 'm']) {
        Some(number) if value.ends_with('m') => (number, 60),
        Some(number) => (number, 1),
        None => (value, 1),
    };
    let amount = number
        .parse::<u64>()
        .ok()
        .and_then(|amount| amount.checked_mul(multiplier))
        .filter(|seconds| *seconds > 0)
        .ok_or_else(|| "timeout must be a positive number of seconds or minutes".to_string())?;
    Ok(Duration::from_secs(amount))
}

struct Failure {
    code: &'static str,
    message: String,
    exit_code: i32,
    /// Text the provider sent before it cut the final reply short.
    partial_reply: String,
}

fn timeout_failure(cleanup_failed: bool) -> Failure {
    if cleanup_failed {
        Failure::new(
            "cleanup_failed",
            "a supervised command group could not be cleaned up after timeout",
            1,
        )
    } else {
        Failure::new("timeout", "headless task timed out", 1)
    }
}

impl Failure {
    fn new(code: &'static str, message: impl Into<String>, exit_code: i32) -> Self {
        Self {
            code,
            message: message.into(),
            exit_code,
            partial_reply: String::new(),
        }
    }
}

async fn read_prompt(args: &CliArgs, deadline: tokio::time::Instant) -> Result<String, Failure> {
    let prompt = args.prompt.as_deref().unwrap_or_default();
    let input = if prompt == "-" {
        if std::io::stdin().is_terminal() {
            return Err(Failure::new(
                "invalid_input",
                "- requires non-terminal stdin",
                2,
            ));
        }
        let mut bytes = Vec::new();
        let mut input = tokio::io::stdin().take((MAX_INPUT_BYTES + 1) as u64);
        match tokio::time::timeout_at(deadline, input.read_to_end(&mut bytes)).await {
            Ok(Ok(_)) => bytes,
            Ok(Err(error)) => {
                return Err(Failure::new(
                    "invalid_input",
                    format!("failed to read stdin: {error}"),
                    2,
                ))
            }
            Err(_) => return Err(Failure::new("timeout", "timed out while reading stdin", 1)),
        }
    } else {
        prompt.as_bytes().to_vec()
    };
    if input.len() > MAX_INPUT_BYTES {
        return Err(Failure::new(
            "input_too_large",
            "prompt exceeds the 1 MiB input limit",
            2,
        ));
    }
    let prompt = String::from_utf8(input)
        .map_err(|_| Failure::new("invalid_input", "prompt is not valid UTF-8", 2))?;
    if prompt.trim().is_empty() {
        return Err(Failure::new("invalid_input", "prompt must not be empty", 2));
    }
    Ok(prompt)
}

fn workspace_root(args: &CliArgs) -> Result<std::path::PathBuf, String> {
    let root = args.workspace_path();
    let canonical = std::fs::canonicalize(&root)
        .map_err(|error| format!("workspace {} is unavailable: {error}", root.display()))?;
    if !canonical.is_dir() {
        return Err(format!(
            "workspace {} is not a directory",
            canonical.display()
        ));
    }
    Ok(canonical)
}

async fn emit_success(
    output: PublicOutput,
    answer: String,
    deadline: tokio::time::Instant,
    cancellation: &mut Cancellation,
) -> i32 {
    if answer.len() > MAX_OUTPUT_BYTES {
        return emit_failure(
            output,
            "output_limit",
            "final answer exceeded 1 MiB",
            1,
            cancellation,
        )
        .await;
    }
    if output == PublicOutput::Jsonl {
        return stream::emit_result(None, 0, deadline, cancellation).await;
    }
    emit_result(
        output,
        PublicResult {
            schema_version: 1,
            status: "completed",
            error_code: None,
            answer,
        },
        deadline,
        cancellation,
    )
    .await
}

async fn emit_failure(
    output: PublicOutput,
    code: &'static str,
    message: &str,
    exit_code: i32,
    cancellation: &mut Cancellation,
) -> i32 {
    let deadline = tokio::time::Instant::now() + Duration::from_millis(250);
    if output == PublicOutput::Jsonl {
        return stream::emit_result(Some(code), exit_code, deadline, cancellation).await;
    }
    if output == PublicOutput::Text {
        let bytes = format!("cosh: {code}: {message}\n");
        let _ = output::write(std::io::stderr(), bytes.as_bytes(), deadline, cancellation).await;
        return exit_code;
    }
    let result = PublicResult {
        schema_version: 1,
        status: "failed",
        error_code: Some(code),
        answer: message.to_string(),
    };
    let _ = emit_result(output, result, deadline, cancellation).await;
    exit_code
}

async fn emit_result(
    output: PublicOutput,
    result: PublicResult,
    deadline: tokio::time::Instant,
    cancellation: &mut Cancellation,
) -> i32 {
    let mut exit_code = 0;
    let mut bytes = if output == PublicOutput::Json {
        match serde_json::to_vec(&result) {
            Ok(bytes) => bytes,
            Err(error) => {
                eprintln!("cosh: failed to serialize result: {error}");
                return 1;
            }
        }
    } else {
        result.answer.into_bytes()
    };
    if bytes.len() > MAX_OUTPUT_BYTES && output == PublicOutput::Json {
        bytes = match serde_json::to_vec(&PublicResult {
            schema_version: 1,
            status: "failed",
            error_code: Some("output_limit"),
            answer: "final result exceeded 1 MiB".to_string(),
        }) {
            Ok(bytes) => bytes,
            Err(error) => {
                eprintln!("cosh: failed to serialize output-limit result: {error}");
                return 1;
            }
        };
        exit_code = 1;
    }
    if bytes.len() > MAX_OUTPUT_BYTES {
        eprintln!("cosh: output_limit: result exceeded 1 MiB");
        return 1;
    }
    if !bytes.ends_with(b"\n") {
        bytes.push(b'\n');
    }
    if output::write(std::io::stdout(), &bytes, deadline, cancellation)
        .await
        .is_err()
    {
        return 1;
    }
    exit_code
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn cancellation_registration_failure_is_not_a_policy_failure() {
        let failure =
            cancellation_registration_failure(std::io::ErrorKind::PermissionDenied.into());
        assert_eq!(failure.code, "runtime_unavailable");
        assert_eq!(failure.exit_code, 1);
        assert!(failure.message.contains("task cancellation"));
    }

    #[test]
    fn ecs_admission_failures_require_credentials() {
        for (code, kind) in [
            (
                "Sysom.Identity.PermissionDenied",
                ProviderFailureKind::PermissionDenied,
            ),
            (
                "Sysom.ServiceNotActivated",
                ProviderFailureKind::ActivationRequired,
            ),
            ("EcsIdentityUnavailable", ProviderFailureKind::Identity),
            ("trial_preferences_disabled", ProviderFailureKind::Identity),
        ] {
            let failure = turn_failure(
                None,
                Some(ProviderFailure {
                    code: code.into(),
                    kind,
                    dispatch: DispatchState::NotDispatched,
                    request_id: None,
                }),
                format!("provider_access:{code}"),
            );
            assert_eq!(failure.code, "auth_required", "{code}");
            assert_eq!(failure.exit_code, 1);
            assert!(failure.message.contains(code));
        }
    }

    #[test]
    fn ecs_model_failures_keep_the_provider_error() {
        for (code, kind, dispatch) in [
            (
                "Sysom.CreditsExhausted",
                ProviderFailureKind::QuotaExhausted,
                DispatchState::NotDispatched,
            ),
            (
                "Sysom.Identity.PermissionDenied",
                ProviderFailureKind::PermissionDenied,
                DispatchState::Accepted,
            ),
        ] {
            let failure = turn_failure(
                None,
                Some(ProviderFailure {
                    code: code.into(),
                    kind,
                    dispatch,
                    request_id: None,
                }),
                format!("provider_access:{code}"),
            );
            assert_eq!(failure.code, "provider_error", "{code}");
        }
    }

    #[test]
    fn timeout_projects_cleanup_failure_without_hiding_normal_timeouts() {
        assert_eq!(timeout_failure(true).code, "cleanup_failed");
        assert_eq!(timeout_failure(false).code, "timeout");
    }
}
