//! Expiring authorization handoff for an external, non-interactive Bash tool.

use std::collections::BTreeMap;
use std::io::{Read as _, Write as _};
use std::path::PathBuf;
use std::time::Duration;

use asc_daemon_protocol::authorization::{AgentPrincipal, ClaimPhase, DecisionVerdict};
use asc_pep_runtime::{
    DaemonAuthorizationClient, LinuxSandboxBackend, PepRuntime, PermissionInput,
    PreparedInvocation, prepare_launch,
};
use serde::Deserialize;

use super::{SandboxError, hook::claim};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ShellInput {
    command: String,
    cwd: PathBuf,
    agent_type: String,
    invocation_id: String,
}

pub(super) fn prepare(client: &DaemonAuthorizationClient) -> Result<u8, SandboxError> {
    let mut bytes = Vec::new();
    std::io::stdin()
        .take(super::MAX_PERMISSION_BYTES + 1)
        .read_to_end(&mut bytes)?;
    if bytes.len() as u64 > super::MAX_PERMISSION_BYTES {
        return Err(SandboxError::TooLarge);
    }
    let input: ShellInput = serde_json::from_slice(&bytes)?;
    if !input.cwd.is_absolute()
        || input.agent_type.is_empty()
        || input.agent_type.len() > 64
        || !input
            .agent_type
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
        || input.invocation_id.len() != 64
        || !input
            .invocation_id
            .bytes()
            .all(|byte| byte.is_ascii_hexdigit())
    {
        return Err(SandboxError::Execution(
            "invalid shell invocation metadata".into(),
        ));
    }

    // The native launcher supplies the target environment on the one-time shell claim.
    let launch = prepare_launch(
        "/bin/bash",
        vec!["-c".into(), input.command.clone()],
        &input.cwd,
        BTreeMap::new(),
    )?;
    let rpc_timeout = (client.timeout / 4).min(Duration::from_secs(5));
    let candidate = crate::commands::propose_shell_policy(
        &client.socket,
        client.timeout.saturating_sub(rpc_timeout * 2),
        input.command,
        launch.cwd.clone(),
    )
    .map_err(|error| SandboxError::Execution(error.to_string()))?;
    let permissions = PermissionInput::parse(&candidate)
        .and_then(|permissions| permissions.with_launch_baseline(&launch))
        .map_err(asc_pep_runtime::PepError::from)?;
    let client = DaemonAuthorizationClient {
        socket: client.socket.clone(),
        timeout: rpc_timeout,
    };
    let mut runtime = PepRuntime::new(LinuxSandboxBackend::installed()?);
    let mut request = PreparedInvocation::new(
        &AgentPrincipal {
            agent_type: Some(input.agent_type),
        },
        launch,
        &permissions,
    )?;
    request.request.context.execution_id = input.invocation_id;
    request.request.context.shell_handoff = true;
    let decision = runtime.authorize_prepared(&request, &client)?;
    if !matches!(
        decision.verdict,
        DecisionVerdict::Allow | DecisionVerdict::Modify
    ) {
        let outcome = runtime.apply(&request, decision, &client, None)?;
        if let Some(error) = outcome.receipt_error {
            return Err(SandboxError::ShellDenialReceipt {
                verdict: outcome.decision.verdict,
                error,
            });
        }
        return Err(SandboxError::Execution(format!(
            "shell authorization did not allow execution ({:?})",
            outcome.decision.verdict
        )));
    }
    let execution = match runtime.prepare_execution(&request, &decision) {
        Ok(execution) => execution,
        Err(error) => {
            PepRuntime::report_failure(&decision, &client, error.to_string())?;
            return Err(error.into());
        }
    };
    claim(
        &client,
        &decision.decision_id,
        ClaimPhase::AcceptShell,
        Some(execution),
        None,
    )?;
    let mut output = std::io::stdout().lock();
    serde_json::to_writer(
        &mut output,
        &serde_json::json!({ "decision_id": decision.decision_id }),
    )?;
    writeln!(output)?;
    Ok(0)
}
