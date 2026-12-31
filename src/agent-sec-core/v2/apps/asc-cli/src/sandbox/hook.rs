//! Cosh keeps approval and foreground execution; the daemon holds the immutable handoff.

use std::ffi::OsStr;
use std::io::{Read as _, Write as _};
use std::path::{Path, PathBuf};
use std::time::Duration;

use asc_daemon_protocol::authorization::{
    AgentPrincipal, BackendSelection, ClaimPhase, ClaimResponse, Decision, DecisionClaim,
    DecisionVerdict, ExecutionPlan, LaunchSpec, LinuxSandboxOptions,
};
use asc_daemon_protocol::{DaemonResponse, error_code};
use asc_pep_runtime::{
    ApprovalHandler, DaemonAuthorizationClient, LinuxSandboxBackend, PepError, PepRuntime,
    PermissionInput, prepare_launch,
};
use clap::Subcommand;
use serde::Deserialize;

use super::{SandboxError, exit_status, read_permissions};

mod additional;
mod guardian;
mod message;
mod template;

pub(super) use message::approval_items;

/// Private entry points called by the packaged Cosh hook and its rewritten command.
#[derive(Debug, Subcommand)]
pub enum HookCommand {
    /// Authorize the Hook JSON from stdin without executing the target.
    Prepare {
        /// Installed template, complete JSON request, or Cedar candidate for this shell launch.
        #[arg(long)]
        permissions: PathBuf,
        /// Optional Cedar runtime preset, combined before invocation and path validation.
        #[arg(long)]
        runtime_permissions: Option<PathBuf>,
        /// Optional installation-owned Landlock mode file.
        #[arg(long)]
        landlock_config: Option<PathBuf>,
    },
    /// Consume a handoff after Cosh has approved the rewritten command.
    Execute {
        /// Opaque reference to the daemon-held invocation.
        decision_id: String,
    },
    /// Close an individual handoff after the host has finished the tool.
    Finish {
        /// Opaque reference from the rewritten tool input.
        decision_id: String,
    },
}

#[derive(Deserialize)]
struct HookInput {
    #[serde(default)]
    command_mode: bool,
    session_id: String,
    guardian: Option<asc_daemon_protocol::guardian::Mode>,
    run_id: Option<String>,
    cwd: PathBuf,
    tool_input: ToolInput,
}

#[derive(Deserialize)]
struct ToolInput {
    command: String,
    additional_permissions: Option<additional::Additional>,
}

struct HostApproved;
impl ApprovalHandler for HostApproved {
    fn ask(&mut self, _: &Decision) -> Result<bool, PepError> {
        // This entry point is the command Cosh runs only after its native approval gate.
        Ok(true)
    }
}

struct ApprovalBound;
impl ApprovalHandler for ApprovalBound {
    fn ask(&mut self, _: &Decision) -> Result<bool, PepError> {
        // The daemon consumed the native one-time approval before releasing this STEP_UP decision.
        Ok(true)
    }
}

impl HookCommand {
    pub(super) fn run(&self, socket: &Path, timeout: Duration) -> Result<u8, SandboxError> {
        let client = DaemonAuthorizationClient {
            socket: socket.to_owned(),
            timeout,
        };
        match self {
            Self::Prepare {
                permissions,
                runtime_permissions,
                landlock_config,
            } => {
                let mode = landlock_config
                    .as_deref()
                    .map(template::landlock_mode)
                    .transpose()?
                    .unwrap_or_default();
                prepare(permissions, runtime_permissions.as_deref(), mode, &client)
            }
            Self::Execute { decision_id } => {
                execute_accepted(&client, decision_id, Some(&mut HostApproved))
            }
            Self::Finish { decision_id } => {
                claim(&client, decision_id, ClaimPhase::Abandon, None, None)?;
                Ok(0)
            }
        }
    }
}

pub(super) fn execute_accepted(
    client: &DaemonAuthorizationClient,
    decision_id: &str,
    host_approval: Option<&mut dyn ApprovalHandler>,
) -> Result<u8, SandboxError> {
    let phase = if host_approval.is_some() {
        ClaimPhase::Execute
    } else {
        ClaimPhase::ExecuteShell
    };
    let mut accepted = claim(client, decision_id, phase, None, None)?
        .authorization
        .ok_or_else(|| SandboxError::Execution("authorization already consumed".into()))?;
    let BackendSelection::LinuxSandbox(options) = accepted.execution.backend else {
        let error = "handoff requires the accepted Linux sandbox backend";
        PepRuntime::report_failure(&accepted.decision, client, error.into())?;
        return Err(SandboxError::Execution(error.into()));
    };
    if phase == ClaimPhase::ExecuteShell {
        if std::env::current_dir().ok().as_deref()
            != Some(Path::new(&accepted.request.context.launch.cwd))
        {
            let error = "shell working directory does not match the authorized invocation";
            PepRuntime::report_failure(&accepted.decision, client, error.into())?;
            return Err(SandboxError::Execution(error.into()));
        }
        // Only the native tool knows its final child environment. Keep values local to the PEP.
        accepted.execution.spec.launch.env = match super::target_environment() {
            Ok(env) => env,
            Err(error) => {
                PepRuntime::report_failure(&accepted.decision, client, error.to_string())?;
                return Err(error);
            }
        };
    }
    let backend = match LinuxSandboxBackend::installed() {
        Ok(backend) => backend.with_options(options),
        Err(error) => {
            PepRuntime::report_failure(&accepted.decision, client, error.to_string())?;
            return Err(error.into());
        }
    };
    let backend = if host_approval.is_none() {
        backend.with_socket_stdio_bridge()
    } else {
        backend
    };
    let step_up = accepted.decision.verdict == DecisionVerdict::StepUp;
    let mut approval_bound = ApprovalBound;
    let approval: Option<&mut dyn ApprovalHandler> = match host_approval {
        Some(handler) => Some(handler),
        None if step_up => Some(&mut approval_bound),
        None => None,
    };
    let outcome = PepRuntime::new(backend).resume(accepted, client, approval)?;
    if let Some(error) = outcome.receipt_error {
        return Err(SandboxError::Execution(format!(
            "execution completed but receipt failed; do not rerun: {error}"
        )));
    }
    exit_status(outcome.result)
}

pub(super) fn claim(
    client: &DaemonAuthorizationClient,
    id: &str,
    phase: ClaimPhase,
    execution: Option<ExecutionPlan>,
    run_id: Option<String>,
) -> Result<ClaimResponse, SandboxError> {
    let response = send_claim(
        client,
        &DecisionClaim {
            decision_id: id.into(),
            execution_id: String::new(),
            shell_input_digest: None,
            phase,
            run_id,
            execution,
        },
    )?;
    match response {
        DaemonResponse::Success(response) if response.result.decision_id == id => {
            Ok(response.result)
        }
        DaemonResponse::Success(_) => Err(SandboxError::Execution(
            "handoff response ID mismatch".into(),
        )),
        DaemonResponse::Error(response) => {
            Err(SandboxError::Execution(response.error.message().into()))
        }
    }
}

fn send_claim(
    client: &DaemonAuthorizationClient,
    claim: &DecisionClaim,
) -> Result<DaemonResponse<ClaimResponse>, SandboxError> {
    asc_daemon_client::authorization_claim(&client.socket, claim, client.timeout)
        .map_err(|error| SandboxError::Execution(error.to_string()))
}

pub(super) fn prepare_shell(
    client: &DaemonAuthorizationClient,
    decision: &Decision,
    execution: ExecutionPlan,
    digest: &str,
) -> Result<ClaimResponse, SandboxError> {
    let response = send_claim(
        client,
        &DecisionClaim {
            decision_id: decision.decision_id.clone(),
            execution_id: String::new(),
            shell_input_digest: Some(digest.into()),
            phase: ClaimPhase::PrepareShell,
            run_id: None,
            execution: Some(execution),
        },
    )?;
    match response {
        DaemonResponse::Success(response)
            if response.result.decision_id == decision.decision_id
                && !response.result.decision_id.is_empty() =>
        {
            Ok(response.result)
        }
        DaemonResponse::Success(_) => Err(SandboxError::Execution(
            "handoff response ID mismatch".into(),
        )),
        DaemonResponse::Error(response)
            if response.error.code.as_str() == error_code::RECEIPT_STORAGE_FAILED =>
        {
            Err(SandboxError::ShellDenialReceipt {
                verdict: decision.verdict,
                error: response.error.message().into(),
            })
        }
        DaemonResponse::Error(response) => {
            Err(SandboxError::Execution(response.error.message().into()))
        }
    }
}

#[derive(Debug)]
pub(super) enum ShellResumeError {
    MissingApproval(String),
    Failed(SandboxError),
}

pub(super) fn resume_shell(
    client: &DaemonAuthorizationClient,
    execution_id: &str,
    digest: &str,
) -> Result<ClaimResponse, ShellResumeError> {
    let response = send_claim(
        client,
        &DecisionClaim {
            decision_id: String::new(),
            execution_id: execution_id.into(),
            shell_input_digest: Some(digest.into()),
            phase: ClaimPhase::ResumeShell,
            run_id: None,
            execution: None,
        },
    )
    .map_err(ShellResumeError::Failed)?;
    match response {
        DaemonResponse::Success(response)
            if !response.result.decision_id.is_empty()
                && response.result.decision_id.len() <= 256 =>
        {
            Ok(response.result)
        }
        DaemonResponse::Success(_) => Err(ShellResumeError::Failed(SandboxError::Execution(
            "handoff response ID mismatch".into(),
        ))),
        DaemonResponse::Error(response)
            if response.error.code.as_str() == error_code::RECEIPT_STORAGE_FAILED =>
        {
            // Only an expired, prepared STEP_UP writes a receipt during resume.
            // The daemon retains it for retry.
            Err(ShellResumeError::Failed(SandboxError::ShellDenialReceipt {
                verdict: DecisionVerdict::StepUp,
                error: response.error.message().into(),
            }))
        }
        DaemonResponse::Error(response)
            if matches!(
                response.error.code.as_str(),
                error_code::NOT_FOUND | error_code::CONFLICT
            ) =>
        {
            Err(ShellResumeError::MissingApproval(
                response.error.message().into(),
            ))
        }
        DaemonResponse::Error(response) => Err(ShellResumeError::Failed(SandboxError::Execution(
            response.error.message().into(),
        ))),
    }
}

fn hook_permissions(
    path: &Path,
    runtime_permissions: Option<&Path>,
    launch: &LaunchSpec,
) -> Result<PermissionInput, SandboxError> {
    let candidate = if path.extension() == Some(OsStr::new("template")) {
        let tmpdir = launch.env.get("TMPDIR").map(String::as_str);
        template::read(path, Path::new(&launch.cwd), tmpdir)?
    } else {
        read_permissions(path)?
    };
    let candidate = match runtime_permissions {
        Some(preset) => candidate.with_runtime(read_permissions(preset)?)?,
        None => candidate,
    };
    Ok(candidate)
}

fn read_hook_input() -> Result<HookInput, SandboxError> {
    let mut bytes = Vec::new();
    std::io::stdin()
        .take(super::MAX_PERMISSION_BYTES + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() as u64 > super::MAX_PERMISSION_BYTES {
        return Err(SandboxError::TooLarge);
    }
    let input: HookInput = serde_json::from_slice(&bytes)?;
    if input.session_id.is_empty()
        || !input.cwd.is_absolute()
        || input.tool_input.command.trim().is_empty()
    {
        return Err(SandboxError::Execution(
            "hook requires session_id, absolute cwd and command".into(),
        ));
    }
    Ok(input)
}

fn build_request(
    permissions: &Path,
    runtime_permissions: Option<&Path>,
    cwd: &Path,
    tool: ToolInput,
) -> Result<asc_pep_runtime::PreparedInvocation, SandboxError> {
    let launch = prepare_launch(
        "/bin/bash",
        vec!["-c".into(), tool.command],
        cwd,
        super::target_environment()?,
    )?;
    let permissions = hook_permissions(permissions, runtime_permissions, &launch)?;
    let principal = AgentPrincipal {
        agent_type: Some("cosh".into()),
    };
    if let Some(extra) = tool.additional_permissions {
        return Ok(asc_pep_runtime::PreparedInvocation::with_additions(
            &principal,
            launch,
            permissions,
            extra.into_targets()?,
        )?);
    }
    let permissions = permissions.with_launch_baseline(&launch)?;
    Ok(asc_pep_runtime::PreparedInvocation::new(
        &principal,
        launch,
        &permissions,
    )?)
}

fn check_decision(
    decision: &Decision,
    client: &DaemonAuthorizationClient,
    requested_extra: bool,
    command_mode: bool,
) -> Result<(), SandboxError> {
    if requested_extra
        && matches!(
            decision.verdict,
            DecisionVerdict::Allow | DecisionVerdict::Modify
        )
    {
        PepRuntime::report_failure(
            decision,
            client,
            "missing approval for additional permissions".into(),
        )?;
        return Err(SandboxError::Execution(
            "additional permissions require a compatible daemon".into(),
        ));
    }
    if command_mode && let Some(path) = additional::missing_output(decision) {
        let reason = format!(
            "PAP removed required write access to {path:?}. Target did not start. Choose a permitted output."
        );
        PepRuntime::report_failure(decision, client, reason.clone())?;
        return Err(SandboxError::Execution(reason));
    }
    Ok(())
}

fn prepare(
    permissions: &Path,
    runtime_permissions: Option<&Path>,
    landlock: super::LandlockMode,
    client: &DaemonAuthorizationClient,
) -> Result<u8, SandboxError> {
    let input = read_hook_input()?;
    // Only model review may use the longer timeout reserved by the command hook.
    let review_client = client;
    let local = input.guardian.map(|_| DaemonAuthorizationClient {
        socket: client.socket.clone(),
        timeout: client.timeout.min(Duration::from_secs(5)),
    });
    let client = local.as_ref().unwrap_or(client);
    if let Some(run) = &input.run_id {
        claim(client, "", ClaimPhase::FinishRun, None, Some(run.clone()))?;
    }
    let request = build_request(
        permissions,
        runtime_permissions,
        &input.cwd,
        input.tool_input,
    )?;
    let mut runtime = PepRuntime::new(
        LinuxSandboxBackend::installed()?.with_options(LinuxSandboxOptions { landlock }),
    );
    let decision = runtime.authorize_prepared(&request, client)?;
    check_decision(
        &decision,
        client,
        !request.request.context.additional_permissions.is_empty(),
        input.command_mode,
    )?;
    let output = if matches!(
        decision.verdict,
        DecisionVerdict::Deny | DecisionVerdict::Defer
    ) {
        let message = message::format(&request.request, &decision, &[]);
        let outcome = runtime.apply(&request, decision, client, None)?;
        if let Some(error) = outcome.receipt_error {
            return Err(SandboxError::Execution(format!(
                "denial receipt failed: {error}"
            )));
        }
        serde_json::json!({"decision":"block", "reason":message, "systemMessage":message})
    } else {
        let execution = match runtime.prepare_execution(&request, &decision) {
            Ok(spec) => spec,
            Err(error) => {
                PepRuntime::report_failure(&decision, client, error.to_string())?;
                if let PepError::BackendStartup(message) = error {
                    return write_block(&message);
                }
                return Err(error.into());
            }
        };
        let mut message = message::format(&request.request, &decision, &execution.spec.path_facts);
        let command = handoff_command(client, &decision.decision_id)?;
        let mut ask = decision.verdict == DecisionVerdict::StepUp;
        claim(
            client,
            &decision.decision_id,
            guardian::accept_phase(ask, input.guardian),
            Some(execution),
            input.run_id,
        )?;
        if ask && let Some(mode) = input.guardian {
            let (action, notice) = guardian::review(
                review_client,
                client,
                mode,
                input.session_id,
                &decision.decision_id,
            );
            match action {
                guardian::Action::Allow => {
                    ask = false;
                    message = message::reviewed(&decision);
                }
                guardian::Action::Ask => {}
                guardian::Action::Block => {
                    claim(
                        client,
                        &decision.decision_id,
                        ClaimPhase::Abandon,
                        None,
                        None,
                    )?;
                    return write_block(notice);
                }
            }
            message.push_str(notice);
        }
        serde_json::json!({
            "decision": if ask { "ask" } else { "allow" },
            "reason":message, "systemMessage":message,
            "hookSpecificOutput":{"tool_input":{"command":command}}
        })
    };
    serde_json::to_writer(std::io::stdout().lock(), &output)?;
    writeln!(std::io::stdout().lock())?;
    Ok(0)
}

fn write_block(message: &str) -> Result<u8, SandboxError> {
    serde_json::to_writer(
        std::io::stdout().lock(),
        &serde_json::json!({"decision":"block", "reason":message, "systemMessage":message}),
    )?;
    Ok(0)
}

fn handoff_command(
    client: &DaemonAuthorizationClient,
    decision_id: &str,
) -> Result<String, SandboxError> {
    let executable = std::env::current_exe()?;
    let executable = executable.to_str().ok_or(SandboxError::Environment)?;
    let socket = client.socket.to_str().ok_or(SandboxError::Environment)?;
    Ok([
        executable,
        "--socket",
        socket,
        "sandbox",
        "hook",
        "execute",
        decision_id,
    ]
    .into_iter()
    .map(shell_quote)
    .collect::<Vec<_>>()
    .join(" "))
}

pub(crate) fn shell_quote(value: &str) -> String {
    format!("'{}'", value.replace('\'', "'\\''"))
}
