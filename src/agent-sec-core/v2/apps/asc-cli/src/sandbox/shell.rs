//! Expiring authorization handoff for an external, non-interactive Bash tool.

use std::collections::BTreeMap;
use std::fmt::Write as _;
use std::io::{Read as _, Write as _};
use std::path::{Path, PathBuf};
use std::time::Duration;

use asc_daemon_protocol::authorization::{
    AgentPrincipal, ApprovalTarget, CommandRequest, Decision, DecisionVerdict, FileRight,
    NetworkMode, OsPermissionSet, RuleEffect,
};
use asc_pep_runtime::{
    DaemonAuthorizationClient, LinuxSandboxBackend, PepRuntime, PermissionInput,
    PreparedInvocation, prepare_launch,
};
use serde::Deserialize;
use sha2::{Digest, Sha256};

use super::SandboxError;
use super::hook::{ShellResumeError, approval_items, prepare_shell, resume_shell};

// AW bounds the complete approval reason in Unicode characters.
const MAX_APPROVAL_REASON_CHARS: usize = 4096;
const MAX_APPROVAL_ENTRY_CHARS: usize = 512;
const MAX_APPROVAL_REPLY_BYTES: usize = 32 * 1024;
const MAX_APPROVAL_ENTRIES: usize = 32;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ShellInput {
    command: String,
    cwd: PathBuf,
    agent_type: String,
    invocation_id: String,
    input_sha256: Option<String>,
    #[serde(default)]
    approval: Option<ApprovalMode>,
}

impl ShellInput {
    // Hash the original command, even when the PDP later returns a modified launch.
    fn digest(&self, canonical_cwd: &Path) -> Result<String, SandboxError> {
        let bytes = serde_json::to_vec(&(
            &self.command,
            canonical_cwd,
            &self.agent_type,
            &self.input_sha256,
        ))?;
        Ok(format!("{:x}", Sha256::digest(bytes)))
    }
}

/// How a native host uses one invocation.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Deserialize)]
#[serde(rename_all = "snake_case")]
enum ApprovalMode {
    /// Evaluate once and prepare a handoff without a native approval prompt.
    Single,
    /// Evaluate once, pin the plan, and report whether the native host must ask.
    Request,
    /// Resume the already prepared decision after the native host approved it.
    Granted,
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
        || std::iter::once(&input.invocation_id)
            .chain(input.input_sha256.iter())
            .any(|value| value.len() != 64 || !value.bytes().all(|byte| byte.is_ascii_hexdigit()))
    {
        return Err(SandboxError::Execution(
            "invalid shell invocation metadata".into(),
        ));
    }
    let total_timeout = client.timeout;
    let rpc_timeout = (total_timeout / 4).min(Duration::from_secs(5));
    let proposal_timeout = total_timeout.saturating_sub(rpc_timeout * 2);
    let client = DaemonAuthorizationClient {
        socket: client.socket.clone(),
        timeout: rpc_timeout,
    };
    if input.approval == Some(ApprovalMode::Granted) {
        let digest = input.digest(&input.cwd.canonicalize()?)?;
        return write_output(&granted(&client, &input.invocation_id, &digest)?);
    }

    // The native launcher supplies the target environment on the one-time shell claim.
    let launch = prepare_launch(
        "/bin/bash",
        vec!["-c".into(), input.command.clone()],
        &input.cwd,
        BTreeMap::new(),
    )?;
    let digest = input.digest(Path::new(&launch.cwd))?;
    let candidate = crate::commands::propose_shell_policy(
        &client.socket,
        proposal_timeout,
        input.command,
        launch.cwd.clone(),
    )
    .map_err(|error| SandboxError::Execution(error.to_string()))?;
    let permissions = PermissionInput::parse(&candidate)
        .and_then(|permissions| permissions.with_launch_baseline(&launch))
        .map_err(asc_pep_runtime::PepError::from)?;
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
    let output = match input.approval {
        None => single(&mut runtime, &request, decision, &client, &digest, false)?,
        Some(ApprovalMode::Single) => {
            single(&mut runtime, &request, decision, &client, &digest, true)?
        }
        Some(ApprovalMode::Request) => confirm(&mut runtime, &request, decision, &client, &digest)?,
        Some(ApprovalMode::Granted) => unreachable!("handled above"),
    };
    write_output(&output)
}

fn granted(
    client: &DaemonAuthorizationClient,
    invocation_id: &str,
    digest: &str,
) -> Result<serde_json::Value, SandboxError> {
    let response = match resume_shell(client, invocation_id, digest) {
        Ok(response) => response,
        Err(ShellResumeError::MissingApproval(error)) => {
            return Err(SandboxError::ShellApprovalNotBound { error });
        }
        Err(ShellResumeError::Failed(error)) => return Err(error),
    };
    let verdict = response
        .verdict
        .ok_or_else(|| SandboxError::Execution("resumed shell decision lacks verdict".into()))?;
    Ok(serde_json::json!({
        "verdict": verdict_name(verdict),
        "decision_id": response.decision_id,
    }))
}

fn write_output(output: &serde_json::Value) -> Result<u8, SandboxError> {
    let mut stdout = std::io::stdout().lock();
    serde_json::to_writer(&mut stdout, output)?;
    writeln!(stdout)?;
    Ok(0)
}

/// Keeps the original single-step contract with one evaluation and one pinned plan.
fn single(
    runtime: &mut PepRuntime,
    request: &PreparedInvocation,
    decision: Decision,
    client: &DaemonAuthorizationClient,
    digest: &str,
    with_verdict: bool,
) -> Result<serde_json::Value, SandboxError> {
    if !with_verdict
        && !matches!(
            decision.verdict,
            DecisionVerdict::Allow | DecisionVerdict::Modify
        )
    {
        return legacy_denial(runtime, request, decision, client);
    }
    match decision.verdict {
        DecisionVerdict::Allow | DecisionVerdict::Modify => {
            let decision_id = pin_and_prepare(runtime, request, &decision, client, digest)?;
            let response = match resume_shell(client, &decision.execution_id, digest) {
                Ok(response) => response,
                Err(ShellResumeError::MissingApproval(error)) => {
                    return Err(SandboxError::Execution(error));
                }
                Err(ShellResumeError::Failed(error)) => return Err(error),
            };
            if response.decision_id != decision_id {
                return Err(SandboxError::Execution(
                    "handoff response ID mismatch".into(),
                ));
            }
            if with_verdict {
                Ok(serde_json::json!({
                    "verdict": verdict_name(decision.verdict),
                    "decision_id": decision_id,
                }))
            } else {
                Ok(serde_json::json!({ "decision_id": decision_id }))
            }
        }
        DecisionVerdict::StepUp => {
            report_blocked(
                &decision,
                client,
                "STEP_UP requires an approval channel".into(),
            )?;
            Err(SandboxError::ShellApprovalNotBound {
                error: "STEP_UP requires an approval channel".into(),
            })
        }
        DecisionVerdict::Deny | DecisionVerdict::Defer => {
            blocked(runtime, request, decision, client)
        }
    }
}

/// Preserves the original single-step denial error for launchers without an approval mode.
fn legacy_denial(
    runtime: &mut PepRuntime,
    request: &PreparedInvocation,
    decision: Decision,
    client: &DaemonAuthorizationClient,
) -> Result<serde_json::Value, SandboxError> {
    let verdict = decision.verdict;
    let outcome = runtime.apply(request, decision, client, None)?;
    if let Some(error) = outcome.receipt_error {
        return Err(SandboxError::ShellDenialReceipt { verdict, error });
    }
    Err(SandboxError::Execution(format!(
        "shell authorization did not allow execution ({verdict:?})"
    )))
}

/// Answers the native host's confirm step with one pinned decision and plan.
fn confirm(
    runtime: &mut PepRuntime,
    request: &PreparedInvocation,
    decision: Decision,
    client: &DaemonAuthorizationClient,
    digest: &str,
) -> Result<serde_json::Value, SandboxError> {
    match decision.verdict {
        DecisionVerdict::Allow | DecisionVerdict::Modify => {
            let decision_id = pin_and_prepare(runtime, request, &decision, client, digest)?;
            Ok(serde_json::json!({
                "verdict": verdict_name(decision.verdict),
                "decision_id": decision_id,
            }))
        }
        DecisionVerdict::StepUp => {
            let reply = match approval_reply(&decision) {
                Ok(reply) => reply,
                Err(error) => {
                    // No handoff exists yet. Close the evaluated decision without asking.
                    report_blocked(&decision, client, error.to_string())?;
                    return Err(error);
                }
            };
            pin_and_prepare(runtime, request, &decision, client, digest)?;
            Ok(reply)
        }
        DecisionVerdict::Deny | DecisionVerdict::Defer => {
            blocked(runtime, request, decision, client)
        }
    }
}

fn report_blocked(
    decision: &Decision,
    client: &DaemonAuthorizationClient,
    reason: String,
) -> Result<(), SandboxError> {
    PepRuntime::report_failure(decision, client, reason).map_err(|error| {
        SandboxError::ShellDenialReceipt {
            verdict: decision.verdict,
            error: error.to_string(),
        }
    })
}

/// Pins the single execution plan and records the prepared shell decision before approval.
fn pin_and_prepare(
    runtime: &mut PepRuntime,
    request: &PreparedInvocation,
    decision: &Decision,
    client: &DaemonAuthorizationClient,
    digest: &str,
) -> Result<String, SandboxError> {
    let execution = match runtime.prepare_execution(request, decision) {
        Ok(execution) => execution,
        Err(error) => {
            report_blocked(decision, client, error.to_string())?;
            return Err(error.into());
        }
    };
    prepare_shell(client, decision, execution, digest)?;
    Ok(decision.decision_id.clone())
}

fn blocked(
    runtime: &mut PepRuntime,
    request: &PreparedInvocation,
    decision: Decision,
    client: &DaemonAuthorizationClient,
) -> Result<serde_json::Value, SandboxError> {
    let verdict = decision.verdict;
    let reason = decision.reason.clone();
    let outcome = runtime.apply(request, decision, client, None)?;
    if let Some(error) = outcome.receipt_error {
        return Err(SandboxError::ShellDenialReceipt { verdict, error });
    }
    Ok(serde_json::json!({
        "verdict": verdict_name(verdict),
        "reason": reason,
    }))
}

fn verdict_name(verdict: DecisionVerdict) -> &'static str {
    match verdict {
        DecisionVerdict::Allow => "allow",
        DecisionVerdict::Deny => "deny",
        DecisionVerdict::Modify => "modify",
        DecisionVerdict::StepUp => "step_up",
        DecisionVerdict::Defer => "defer",
    }
}

/// Build the whole reply before preparing a handoff. The Provider reads one
/// newline-terminated JSON message, so account for UTF-8 and JSON escaping too.
fn approval_reply(decision: &Decision) -> Result<serde_json::Value, SandboxError> {
    for explain in [true, false] {
        let (reason, requested_permissions) = approval_details(decision, explain)?;
        let reply = serde_json::json!({
            "verdict": "step_up",
            "decision_id": decision.decision_id,
            "reason": reason,
            "requested_permissions": requested_permissions,
        });
        if serde_json::to_vec(&reply)?.len() < MAX_APPROVAL_REPLY_BYTES {
            return Ok(reply);
        }
    }
    Err(approval_too_large())
}

fn approval_too_large() -> SandboxError {
    SandboxError::Execution(
        "the executable, arguments, working directory and required permissions exceed the AW approval limit"
            .into(),
    )
}

/// AW presents the reason and requested permissions together. Keep every target
/// intact in at least one of them, including exclusions on a directory grant.
fn approval_details(
    decision: &Decision,
    explain: bool,
) -> Result<(String, BTreeMap<String, Vec<String>>), SandboxError> {
    let permissions = decision.effective_permissions.as_ref().ok_or_else(|| {
        SandboxError::Execution("approval request lacks effective permissions".into())
    })?;
    let private_cwd = is_private_cwd(permissions, &decision.launch.cwd);
    let mut requested = BTreeMap::new();
    let mut filesystem = Vec::new();
    let mut details = String::new();
    let mut network = network_name(permissions).to_owned();
    let items = approval_items(decision, "Policy requires explicit confirmation.");
    for (target, reasons) in items {
        let joined = reasons.into_iter().collect::<Vec<_>>().join("; ");
        match target {
            ApprovalTarget::Filesystem {
                path,
                right,
                excluded_paths,
                ..
            } => {
                let scope = if *right == FileRight::Read
                    && path == &decision.launch.cwd
                    && excluded_paths.is_empty()
                {
                    if private_cwd {
                        format!("enter private working directory {path:?}")
                    } else {
                        format!("read host directory {path:?}")
                    }
                } else {
                    file_scope(*right, path, excluded_paths)
                };
                let _ = write!(details, "\n{scope}\n  reason: {}", sanitize_text(&joined));
                filesystem.push((scope, joined));
            }
            ApprovalTarget::Network => {
                let _ = write!(
                    details,
                    "\nNetwork access (any host or port)\n  reason: {}",
                    sanitize_text(&joined)
                );
                network = with_explanation(network, &joined, explain);
            }
            ApprovalTarget::Execution { original_request } => {
                let label = if *original_request {
                    "original request"
                } else {
                    "execution"
                };
                let _ = write!(
                    details,
                    "\nApproval detail ({label}): {}",
                    sanitize_text(&joined)
                );
            }
        }
    }
    if decision.approval_requirements.is_empty() {
        // Older decisions lack per-target provenance. Disclose the effective
        // rules, including denies, instead of guessing which rule triggered ask.
        for rule in &permissions.filesystem.rules {
            let effect = match rule.effect {
                RuleEffect::Allow => "allow",
                RuleEffect::Deny => "deny",
            };
            for right in &rule.rights {
                let scope = file_scope(*right, &rule.path, &rule.excluded_paths);
                filesystem.push((format!("{effect} {scope}"), String::new()));
            }
        }
        filesystem.sort_unstable();
        filesystem.dedup();
    }
    requested.insert("network".to_owned(), vec![network]);

    // Reserve the structured slots for the longest entries that fit. This
    // minimizes the number of characters that must spill into the reason.
    if filesystem.len() > MAX_APPROVAL_ENTRIES {
        filesystem.sort_by_cached_key(|(scope, _)| std::cmp::Reverse(scope.chars().count()));
    }
    let mut entries = Vec::new();
    let mut overflow = String::new();
    for (scope, message) in filesystem {
        if entries.len() < MAX_APPROVAL_ENTRIES && scope.chars().count() <= MAX_APPROVAL_ENTRY_CHARS
        {
            entries.push(with_explanation(scope, &message, explain));
        } else {
            let _ = write!(overflow, "\n{scope}");
        }
    }
    if !entries.is_empty() {
        requested.insert("filesystem".to_owned(), entries);
    }
    let reason = approval_reason(decision, private_cwd, &details, &overflow, explain)?;
    Ok((reason, requested))
}

fn approval_reason(
    decision: &Decision,
    private_cwd: bool,
    details: &str,
    overflow: &str,
    explain: bool,
) -> Result<String, SandboxError> {
    let cwd_label = if private_cwd {
        "Private working directory"
    } else {
        "Working directory"
    };
    let launch = format!(
        "\nExecutable: {:?}\nArguments: {}\n{cwd_label}: {:?}",
        decision.launch.resolved_program,
        shell_argv(&decision.launch),
        decision.launch.cwd,
    );
    let available = MAX_APPROVAL_REASON_CHARS
        .checked_sub(launch.chars().count())
        .ok_or_else(approval_too_large)?;
    // Include the detailed copy only when it fits in full. Never cut through
    // a target, even if another copy is available in requested_permissions.
    let scope = if explain && overflow.is_empty() && details.chars().count() <= available {
        details
    } else {
        overflow
    };
    let available = available
        .checked_sub(scope.chars().count())
        .ok_or_else(approval_too_large)?;
    let mut reason = String::new();
    if explain {
        let mut prefix = String::from("Security policy requires one-time approval for this call.");
        if !decision.reason.trim().is_empty() {
            prefix.push_str("\nPolicy reason: ");
            prefix.push_str(&sanitize_text(decision.reason.trim()));
        }
        reason.extend(prefix.chars().take(available));
        if !reason.is_empty() && reason.len() < prefix.len() {
            reason.pop();
            reason.push('…');
        }
    }
    reason.push_str(scope);
    reason.push_str(&launch);
    Ok(reason)
}

fn is_private_cwd(permissions: &OsPermissionSet, cwd: &str) -> bool {
    // The PDP also uses a read target for entry alone. A validated cwd_entry
    // cannot be denied read, and either read or write on an ancestor exposes it.
    permissions.execution.cwd_entry.as_deref() == Some(cwd)
        && !permissions
            .filesystem
            .rules
            .iter()
            .any(|rule| rule.effect == RuleEffect::Allow && rule.covers_path(cwd, true))
}

fn file_scope(right: FileRight, path: &str, excluded_paths: &[String]) -> String {
    let mut scope = format!("{} {path:?}", right_label(right));
    for excluded in excluded_paths {
        let _ = write!(scope, " excluding {excluded:?}");
    }
    scope
}

fn with_explanation(scope: String, message: &str, explain: bool) -> String {
    if explain && !message.is_empty() {
        let entry = format!("{scope} - {}", sanitize_entry(message));
        if entry.chars().count() <= MAX_APPROVAL_ENTRY_CHARS {
            return entry;
        }
    }
    scope
}

fn right_label(right: FileRight) -> &'static str {
    match right {
        FileRight::Read => "read",
        FileRight::Write => "write",
    }
}

fn shell_argv(launch: &CommandRequest) -> String {
    // The backend passes the original program as argv[0] even when it
    // resolves to a different executable. Quote each argument separately.
    let argv: Vec<_> = std::iter::once(&launch.program)
        .chain(&launch.args)
        .collect();
    format!("{argv:?}")
}

fn network_name(permissions: &OsPermissionSet) -> &'static str {
    match permissions.network.mode {
        NetworkMode::Off => "off",
        NetworkMode::Full => "full",
    }
}

/// Keeps the approval prompt printable in the native presenter.
fn sanitize_text(text: &str) -> String {
    text.chars()
        .map(|character| {
            if character.is_control() && !matches!(character, '\n' | '\t' | '\r') {
                '?'
            } else {
                character
            }
        })
        .collect()
}

/// Provider permission items cannot contain any control character.
fn sanitize_entry(text: &str) -> String {
    let cleaned = text
        .chars()
        .map(|character| match character {
            '\n' | '\r' | '\t' => ' ',
            character if character.is_control() => '?',
            character => character,
        })
        .collect::<String>();
    if cleaned.trim().is_empty() {
        "unspecified".into()
    } else {
        cleaned
    }
}

#[cfg(test)]
mod tests;
