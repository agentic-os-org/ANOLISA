//! Prepare a daemon-held invocation, or ask the native host for its one-time approval.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};
use std::sync::atomic::AtomicBool;
use std::time::{Duration, Instant};

use aw_exec::{CommandSpec, Limits};
use serde::{Deserialize, Serialize};
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

const EX_IOERR_RECEIPT: i32 = 74;
const EX_NOPERM_APPROVAL: i32 = 77;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct CliReply {
    verdict: String,
    #[serde(default)]
    decision_id: Option<String>,
    #[serde(default)]
    reason: Option<String>,
    #[serde(default)]
    requested_permissions: Option<BTreeMap<String, Vec<String>>>,
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum Approval {
    Single,
    Request,
    Granted,
}

#[derive(Serialize)]
struct ShellInvocation {
    #[serde(skip)]
    input: Map<String, Value>,
    command: String,
    cwd: PathBuf,
    agent_type: String,
    invocation_id: String,
    input_sha256: String,
    approval: Approval,
}

enum CliFailure {
    Deadline,
    Transport,
    ReceiptFailed,
    ApprovalNotBound,
    Rejected,
}

impl CliFailure {
    fn code(&self) -> &'static str {
        match self {
            Self::Deadline => "deadline_exceeded",
            Self::Transport => "shell_prepare_transport_error",
            Self::ReceiptFailed => "shell_denial_receipt_failed",
            Self::ApprovalNotBound => "shell_approval_not_granted",
            Self::Rejected => "shell_prepare_rejected",
        }
    }
}

/// Confirm step: ask the native host when the PDP requires one-time approval.
pub(super) fn confirm(
    request: &Value,
    selectors: &[String],
    cli: &Path,
    socket: &Path,
    budget: Duration,
) -> Result<Map<String, Value>, &'static str> {
    let call = match invocation(request, selectors, Approval::Request) {
        Ok(call) => call,
        Err(reason) => return reject_scope(request, reason),
    };
    let reply = match run_cli(&call, cli, socket, budget) {
        Ok(reply) => reply,
        Err(CliFailure::ApprovalNotBound) => return Err("shell_approval_not_granted"),
        Err(failure) => return Err(failure.code()),
    };
    match reply.verdict.as_str() {
        "allow" | "modify" => Ok(effects(request, json!([]))),
        "step_up" => {
            if !super::admitted(request, "ask") {
                return Err("approval_not_admitted");
            }
            // The CLI supplies a default explanation when policy prose is missing.
            // Its entire reason also carries the final launch and any overflow targets.
            let text = reply
                .reason
                .filter(|reason| !reason.trim().is_empty())
                .ok_or("incomplete_shell_approval")?;
            let permissions = reply
                .requested_permissions
                .filter(|p| {
                    p.contains_key("network")
                        && p.values().all(|entries| {
                            !entries.is_empty()
                                && entries.iter().all(|item| !item.trim().is_empty())
                        })
                })
                .ok_or("incomplete_shell_approval")?;
            Ok(effects(
                request,
                json!([{
                    "type":"ask", "reason_code":"shell_step_up", "text":text,
                    "requested_permissions":permissions
                }]),
            ))
        }
        "deny" | "defer" => reject_scope(request, "shell_denied"),
        _ => Err("invalid_shell_handoff"),
    }
}

/// Single step: evaluate once, run a prepared handoff, and replace the command.
pub(super) fn single(
    request: &Value,
    selectors: &[String],
    cli: &Path,
    socket: &Path,
    budget: Duration,
) -> Result<Map<String, Value>, &'static str> {
    let call = match invocation(request, selectors, Approval::Single) {
        Ok(call) => call,
        Err(reason) => return reject_scope(request, reason),
    };
    let reply = match run_cli(&call, cli, socket, budget) {
        Ok(reply) => reply,
        Err(CliFailure::ApprovalNotBound) => {
            return reject_scope(request, "shell_approval_not_granted")
        }
        Err(failure) => return Err(failure.code()),
    };
    match reply.verdict.as_str() {
        "allow" | "modify" => {
            let decision_id = reply.decision_id.ok_or("invalid_shell_handoff")?;
            let mut call = call;
            replace_command(&mut call, request, cli, socket, &decision_id)?;
            Ok(Map::from_iter([
                ("input_digest".into(), request["input_digest"].clone()),
                (
                    "effects".into(),
                    json!([{"type":"replace_input","input":call.input,"reason_code":"sandbox_shell"}]),
                ),
            ]))
        }
        "step_up" => reject_scope(request, "shell_approval_not_granted"),
        "deny" | "defer" => reject_scope(request, "shell_denied"),
        _ => Err("invalid_shell_handoff"),
    }
}

/// Wrap step: replace only the native command with the one-time sandbox launcher.
pub(super) fn wrap(
    request: &Value,
    selectors: &[String],
    cli: &Path,
    socket: &Path,
    budget: Duration,
) -> Result<Map<String, Value>, &'static str> {
    let mut call = match invocation(request, selectors, Approval::Granted) {
        Ok(call) => call,
        Err(reason) => return reject_scope(request, reason),
    };
    let reply = match run_cli(&call, cli, socket, budget) {
        Ok(reply) => reply,
        Err(CliFailure::ApprovalNotBound) => {
            return reject_scope(request, "shell_approval_not_granted")
        }
        Err(failure) => return Err(failure.code()),
    };
    match reply.verdict.as_str() {
        "allow" | "modify" | "step_up" => {
            let decision_id = reply.decision_id.ok_or("invalid_shell_handoff")?;
            replace_command(&mut call, request, cli, socket, &decision_id)?;
            Ok(Map::from_iter([
                ("input_digest".into(), request["input_digest"].clone()),
                (
                    "effects".into(),
                    json!([{"type":"replace_input","input":call.input,"reason_code":"sandbox_shell"}]),
                ),
            ]))
        }
        "deny" | "defer" => reject_scope(request, "shell_denied"),
        _ => Err("invalid_shell_handoff"),
    }
}

fn replace_command(
    call: &mut ShellInvocation,
    _request: &Value,
    cli: &Path,
    socket: &Path,
    decision_id: &str,
) -> Result<(), &'static str> {
    let launcher = [
        cli.to_str().ok_or("invalid_shell_launcher")?,
        "--socket",
        socket.to_str().ok_or("invalid_shell_launcher")?,
        "sandbox",
        "execute-shell",
        decision_id,
    ]
    .map(shell_quote)
    .join(" ");
    call.input.insert("command".into(), json!(launcher));
    Ok(())
}

fn invocation(
    request: &Value,
    selectors: &[String],
    approval: Approval,
) -> Result<ShellInvocation, &'static str> {
    let event = &request["event"];
    let adapter = identifier(&event["agent"]["adapter"])?;
    let native_name = identifier(&event["tool"]["native_name"])?;
    let native = format!("native:{adapter}:{native_name}");
    if !selectors.iter().any(|selector| {
        *selector == native || (selector == "bash" && event["tool"]["name"] == "bash")
    }) {
        return Err("unexpected_shell_tool");
    }
    let input = event["tool"]["input"]
        .as_object()
        .ok_or("invalid_shell_input")?
        .clone();
    let command = input
        .get("command")
        .and_then(Value::as_str)
        .filter(|command| !command.trim().is_empty())
        .ok_or("invalid_shell_command")?
        .to_owned();
    let cwd = std::env::current_dir().map_err(|_| "invalid_shell_cwd")?;
    if let Some(workdir) = input.get("workdir").filter(|value| !value.is_null()) {
        let workdir = Path::new(workdir.as_str().ok_or("invalid_shell_cwd")?);
        if !workdir.is_absolute() || workdir.canonicalize().ok().as_deref() != Some(cwd.as_path()) {
            return Err("shell_cwd_mismatch");
        }
    }
    // AW supplies the adapter and native call identity. The launcher independently
    // checks the actual directory, including targets whose hook has no cwd field.
    let session = identifier(&event["session_id"])?;
    let call = identifier(&event["tool"]["call_id"])?;
    let binding = identifier(&event["agent"]["binding_id"])?;
    // The host must assign a fresh call ID on retry, even after expiry. Only
    // confirm and wrap share it. The CLI binds the original input separately.
    let identity = &request["identity"];
    let invocation = json!([
        adapter,
        binding,
        event["agent"]["instance_id"],
        session,
        identity["session"]["binding_generation"],
        identity["invocation"]["task_id"],
        event["tool"]["name"],
        native_name,
        call
    ]);
    let invocation_id = format!("{:x}", Sha256::digest(invocation.to_string().as_bytes()));
    Ok(ShellInvocation {
        input,
        command,
        cwd,
        agent_type: adapter.to_owned(),
        invocation_id,
        input_sha256: identifier(&identity["invocation"]["input_sha256"])?.to_owned(),
        approval,
    })
}

fn run_cli(
    call: &ShellInvocation,
    cli: &Path,
    socket: &Path,
    budget: Duration,
) -> Result<CliReply, CliFailure> {
    let deadline = Instant::now()
        .checked_add(budget)
        .ok_or(CliFailure::Transport)?;
    let body = serde_json::to_vec(call).map_err(|_| CliFailure::Transport)?;
    let timeout_ms = deadline
        .saturating_duration_since(Instant::now())
        .as_millis()
        .min(u32::MAX as u128);
    if timeout_ms == 0 {
        return Err(CliFailure::Deadline);
    }
    let prepared = aw_exec::run(
        &CommandSpec {
            program: cli.to_owned(),
            args: vec![
                "--socket".into(),
                socket.into(),
                "--timeout-ms".into(),
                timeout_ms.to_string().into(),
                "sandbox".into(),
                "prepare-shell".into(),
            ],
            cwd: call.cwd.clone(),
            environment: std::env::vars_os().collect(),
        },
        &body,
        Limits {
            input_bytes: aw_provider::MAX_MESSAGE_BYTES,
            // A 4096-character approval can occupy 16 KiB before permission entries and JSON.
            stdout_bytes: 32 * 1024,
            stderr_bytes: 65536,
        },
        deadline,
        &AtomicBool::new(false),
    )
    .map_err(|error| match error {
        aw_exec::Error::DeadlineExceeded => CliFailure::Deadline,
        _ => CliFailure::Transport,
    })?;
    match prepared.status.code() {
        Some(0) => {}
        Some(EX_IOERR_RECEIPT) => return Err(CliFailure::ReceiptFailed),
        Some(EX_NOPERM_APPROVAL) => return Err(CliFailure::ApprovalNotBound),
        _ => return Err(CliFailure::Rejected),
    }
    let reply: CliReply =
        serde_json::from_slice(&prepared.stdout).map_err(|_| CliFailure::Rejected)?;
    if !matches!(
        reply.verdict.as_str(),
        "allow" | "modify" | "step_up" | "deny" | "defer"
    ) || reply
        .decision_id
        .as_deref()
        .is_some_and(|id| !valid_decision_id(id))
    {
        return Err(CliFailure::Rejected);
    }
    Ok(reply)
}

fn valid_decision_id(id: &str) -> bool {
    !id.is_empty()
        && id.len() <= 256
        && id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
}

fn identifier(value: &Value) -> Result<&str, &'static str> {
    value
        .as_str()
        .filter(|value| !value.is_empty())
        .ok_or("missing_shell_identity")
}

fn effects(request: &Value, effects: Value) -> Map<String, Value> {
    Map::from_iter([
        ("input_digest".to_owned(), request["input_digest"].clone()),
        ("effects".to_owned(), effects),
    ])
}

fn reject_scope(request: &Value, reason: &'static str) -> Result<Map<String, Value>, &'static str> {
    if super::admitted(request, "block") {
        Ok(super::effect_fields(request, "block", reason))
    } else {
        Err(reason)
    }
}

fn shell_quote(text: &str) -> String {
    format!("'{}'", text.replace('\'', "'\\''"))
}
