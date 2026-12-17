use std::io;
use std::process::ExitCode;

use asc_cli::{
    Cli, InputError, Plan,
    capabilities::process_environment,
    output::{
        render_pii_scan, render_policy, render_prompt_warmup, render_scan_code, render_scan_prompt,
        render_skill_sec, warn_multi_turn_incomplete,
    },
};
use asc_daemon_protocol::{DaemonResponse, RequestId, error_code};

fn main() -> ExitCode {
    let cli = match Cli::parse_from(std::env::args_os()) {
        Ok(cli) => cli,
        Err(error) => {
            // Events diagnostics retain V1 wording and usage exit codes.
            if let Some(input @ InputError::Events(_)) = std::error::Error::source(&error)
                .and_then(|source| source.downcast_ref::<InputError>())
            {
                eprintln!("{input}");
                return ExitCode::from(2);
            }
            if error.kind() == clap::error::ErrorKind::InvalidValue
                && matches!(error.get(clap::error::ContextKind::InvalidValue), Some(clap::error::ContextValue::String(value)) if value.is_empty())
                && let Some(clap::error::ContextValue::String(argument)) =
                    error.get(clap::error::ContextKind::InvalidArg)
                && let Some(option @ ("--event-type" | "--category")) =
                    argument.split_whitespace().next()
            {
                eprintln!("Error: Option '{option}' requires an argument.");
                return ExitCode::from(2);
            }
            let code = if error.get(clap::error::ContextKind::Custom).is_some() {
                1
            } else if error.use_stderr() {
                2
            } else {
                0
            };
            return if error.print().is_ok() {
                ExitCode::from(code)
            } else {
                ExitCode::FAILURE
            };
        }
    };
    // Assessment owns its lifecycle and must start before telemetry threads.
    if let Plan::SkillScore(command) = cli.plan() {
        return exec_score(command);
    }
    run_observed(&cli)
}

fn run_observed(cli: &Cli) -> ExitCode {
    let runtime = match asc_observability::init_runtime("agent-sec-cli") {
        Ok(runtime) => runtime,
        Err(reason) => {
            asc_observability::report_startup_error(&format!("otel: {reason}"));
            return ExitCode::FAILURE;
        }
    };
    let mut labels = cli
        .context()
        .get::<asc_observability::CompatibilityCorrelation>()
        .cloned()
        .unwrap_or_default();
    labels.invocation_label = std::env::var("AGENT_SEC_INVOCATION_ID")
        .ok()
        .as_deref()
        .and_then(asc_observability::normalize);
    let parent = cli.context().with_value(labels);
    let result = {
        let span = asc_observability::parent_span(
            tracing::info_span!(parent: None, "cli.command"),
            parent,
        );
        span.in_scope(|| {
            let _context = asc_observability::request_context().attach();
            asc_observability::report_propagation_issues();
            let result = run(cli);
            let success = matches!(result, Ok(0));
            if success {
                asc_observability::mark_success();
            } else {
                asc_observability::mark_error("command_failed");
            }
            asc_observability::diagnostic(if success {
                "command_completed"
            } else {
                "command_failed"
            });
            result
        })
    };
    // Diagnostic draining is best effort and cannot delay exit indefinitely.
    runtime.shutdown(std::time::Duration::from_millis(50));
    match result {
        Ok(code) => ExitCode::from(code),
        Err(RunError::Input(InputError::AnalyzeInput { code, message })) => {
            let result = serde_json::json!({"schema_version":"1","engine_version":env!("CARGO_PKG_VERSION"),"status":"error","coverage_complete":false,"scanners":[],"errors":[{"code":code,"message":message}]});
            println!("{result}");
            ExitCode::from(2)
        }
        // Scan and events commands own their usage hints, so those errors
        // render verbatim instead of behind the generic prefix.
        Err(RunError::Input(input) | RunError::Events(asc_cli::EventsRunError::Input(input)))
            if input.is_usage_hint() =>
        {
            eprintln!("{input}");
            ExitCode::FAILURE
        }
        Err(error @ RunError::Input(InputError::EmptyCode | InputError::Observability(_))) => {
            eprintln!("{error}");
            ExitCode::FAILURE
        }
        Err(RunError::Intent(error)) => {
            eprintln!("agent-sec-cli: {error}");
            ExitCode::from(error.exit_code())
        }
        Err(RunError::Sandbox(
            error @ asc_cli::sandbox::SandboxError::ShellDenialReceipt { .. },
        )) => {
            eprintln!("agent-sec-cli: {error}");
            ExitCode::from(74) // EX_IOERR in the prepare-shell contract.
        }
        Err(RunError::Sandbox(
            error @ asc_cli::sandbox::SandboxError::ShellApprovalNotBound { .. },
        )) => {
            eprintln!("agent-sec-cli: {error}");
            ExitCode::from(77) // EX_NOPERM in the prepare-shell contract.
        }
        Err(error) => {
            eprintln!("agent-sec-cli: {error}");
            ExitCode::FAILURE
        }
    }
}

fn exec_score(command: &asc_cli::SkillScoreCommand) -> ExitCode {
    ExitCode::from(command.execute())
}

fn run(cli: &Cli) -> Result<u8, RunError> {
    let socket = match cli.plan() {
        #[cfg(target_os = "linux")]
        Plan::Landlock(command) => return Ok(command.run()?),
        Plan::Sandbox(command) => {
            return Ok(command.run(cli.socket(), cli.timeout())?);
        }
        // The capability view describes the environment this process inherited,
        // so it must resolve it here rather than through a daemon.
        Plan::Local(command) => {
            return command
                .render(
                    &process_environment(),
                    &mut io::stdout().lock(),
                    &mut io::stderr(),
                )
                .map_err(RunError::Output);
        }
        // The baseline is embedded in this binary, so printing it needs neither
        // a daemon nor any host state.
        Plan::PolicyDefault(command) => return render_policy_default(command),
        Plan::ObservabilitySchema => return render_observability_schema(),
        Plan::Daemon { socket } => socket,
        // main handles assessment before entering this observed command path.
        Plan::SkillScore(_) => unreachable!("assessment exec is handled before runtime startup"),
    };
    if let Some(result) = run_owned_transport(cli, socket) {
        return result;
    }
    // Scan-prompt resolves its own request batch (one per input line or
    // conversation payload) and prints diagnostics around them, so it owns
    // its transport loop instead of sharing the single-request path.
    if cli.is_scan_prompt() {
        let run = cli.prompt_scan_run().map_err(RunError::Input)?;
        for warning in &run.warnings {
            eprintln!("{warning}");
        }
        // A warmup is one readiness probe whose fixed-text message contract
        // replaces the per-result rendering and multi-turn diagnostics of
        // scans, so it dispatches before the scan loop.
        if run.is_warmup
            && let Some(request) = run.requests.first()
        {
            let response = asc_daemon_client::call(socket, request, cli.timeout())
                .map_err(RunError::Client)?;
            return render_prompt_warmup(
                &response,
                &run.mode,
                &mut io::stdout().lock(),
                &mut io::stderr().lock(),
            )
            .map_err(RunError::Output);
        }
        // Every input source rejects an empty selection, so the batch always
        // holds at least one request and each response prints a verdict.
        let mut exit_code = 0;
        for request in &run.requests {
            let response = asc_daemon_client::call(socket, request, cli.timeout())
                .map_err(RunError::Client)?;
            let code = render_scan_prompt(
                &response,
                run.format,
                &mut io::stdout().lock(),
                &mut io::stderr().lock(),
            )
            .map_err(RunError::Output)?;
            if run.is_multi_turn {
                warn_multi_turn_incomplete(&response, &mut io::stderr().lock())
                    .map_err(RunError::Output)?;
            }
            exit_code = exit_code.max(code);
        }
        return Ok(exit_code);
    }
    // Events owns its transport loop: pagination, count projection, and the
    // v1 output contract cannot be served by the single-request path.
    if let Some(events) = cli.events() {
        return events
            .run(
                socket,
                cli.timeout(),
                &mut io::stdout().lock(),
                &mut io::stderr(),
            )
            .map_err(RunError::Events);
    }
    let request = match cli.request() {
        Err(InputError::CedarSchema(error)) => return render_schema_error(&error),
        result => result?,
    };
    let response =
        asc_daemon_client::call(socket, &request, cli.timeout()).map_err(RunError::Client)?;
    let result = if let Some(format) = cli.pii_format() {
        render_pii_scan(
            &response,
            format,
            &mut io::stdout().lock(),
            &mut io::stderr(),
        )
    } else if cli.is_skill_sec() {
        render_skill_sec(
            &response,
            &mut io::stdout().lock(),
            &mut io::stderr(),
            |output| cli.after_success(&request, output),
        )
    } else if cli.is_observability_record() {
        asc_cli::output::render_observability_record(&response, &mut io::stderr())
    } else if cli.is_scan_code() {
        render_scan_code(&response, &mut io::stdout().lock(), &mut io::stderr())
    } else {
        render_policy(&response, &mut io::stdout().lock(), &mut io::stderr())
    };
    result.map_err(RunError::Output)
}

/// Commands that page, review or exec around their own daemon calls.
fn run_owned_transport(cli: &Cli, socket: &std::path::Path) -> Option<Result<u8, RunError>> {
    if let Some(result) = cli.run_intent(socket) {
        return Some(result.map_err(RunError::Intent));
    }
    let result = cli
        .run_observability_query(socket)
        .or_else(|| cli.run_gateway(socket, &mut io::stdout().lock(), &mut io::stderr()))
        .or_else(|| {
            cli.run_inject_credential(socket, &mut io::stdout().lock(), &mut io::stderr())
        })?;
    Some(result.map_err(RunError::Output))
}

/// Prints the default policy embedded in this binary, which needs neither a
/// daemon nor any host state.
fn render_policy_default(command: &asc_cli::DefaultPolicy) -> Result<u8, RunError> {
    command
        .render(&mut io::stdout().lock())
        .map_err(RunError::Output)?;
    Ok(0)
}

fn render_schema_error(error: &asc_policy_cedar::CedarError) -> Result<u8, RunError> {
    // The CLI rejected this input before the daemon could assign a request ID.
    let id = RequestId::new(format!("cli-{}", uuid::Uuid::new_v4()))
        .expect("CLI request IDs have a non-empty prefix");
    let response = DaemonResponse::error(id, error_code::INVALID_ARGUMENT, &error.to_string());
    render_policy(&response, &mut io::stdout().lock(), &mut io::stderr()).map_err(RunError::Output)
}

/// Prints the observability record schema from this binary.
fn render_observability_schema() -> Result<u8, RunError> {
    use std::io::Write;

    let schema = asc_observability::observability_record_json_schema();
    let text = serde_json::to_string_pretty(&schema)
        .map_err(|error| RunError::Output(io::Error::other(error)))?;
    writeln!(io::stdout().lock(), "{text}").map_err(RunError::Output)?;
    Ok(0)
}

#[derive(Debug, thiserror::Error)]
enum RunError {
    #[error(transparent)]
    Sandbox(#[from] asc_cli::sandbox::SandboxError),
    #[error(transparent)]
    Intent(#[from] asc_cli::IntentFailure),
    #[error(transparent)]
    Input(#[from] InputError),
    #[error(transparent)]
    Events(#[from] asc_cli::EventsRunError),
    #[error(transparent)]
    Client(#[from] asc_daemon_client::ClientError),
    #[error(transparent)]
    Output(#[from] io::Error),
}
