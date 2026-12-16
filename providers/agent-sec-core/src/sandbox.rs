//! Prepare a daemon-held invocation and replace just the native command field.

use std::path::Path;
use std::sync::atomic::AtomicBool;
use std::time::{Duration, Instant};

use aw_exec::{CommandSpec, Limits};
use serde::Deserialize;
use serde_json::{json, Map, Value};
use sha2::{Digest, Sha256};

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct PreparedShell {
    decision_id: String,
}

pub(super) fn wrap(
    request: &Value,
    selectors: &[String],
    cli: &Path,
    socket: &Path,
    budget: Duration,
) -> Result<Map<String, Value>, &'static str> {
    let deadline = Instant::now().checked_add(budget).ok_or("invalid_budget")?;
    let event = &request["event"];
    let adapter = identifier(&event["agent"]["adapter"])?;
    let native_name = identifier(&event["tool"]["native_name"])?;
    let native = format!("native:{adapter}:{native_name}");
    if !selectors.iter().any(|selector| {
        *selector == native || (selector == "bash" && event["tool"]["name"] == "bash")
    }) {
        return reject_scope(request, "unexpected_shell_tool");
    }
    let mut input = event["tool"]["input"]
        .as_object()
        .ok_or("invalid_shell_input")?
        .clone();
    let command = input
        .get("command")
        .and_then(Value::as_str)
        .filter(|command| !command.trim().is_empty())
        .ok_or("invalid_shell_command")?;
    let cwd = std::env::current_dir().map_err(|_| "invalid_shell_cwd")?;
    if let Some(workdir) = input.get("workdir").filter(|value| !value.is_null()) {
        let workdir = Path::new(workdir.as_str().ok_or("invalid_shell_cwd")?);
        if !workdir.is_absolute() || workdir.canonicalize().ok().as_deref() != Some(cwd.as_path()) {
            return reject_scope(request, "shell_cwd_mismatch");
        }
    }
    // AW supplies the adapter and native call identity. The launcher independently
    // checks the actual directory, including targets whose hook has no cwd field.
    let session = identifier(&event["session_id"])?;
    let call = identifier(&event["tool"]["call_id"])?;
    let binding = identifier(&event["agent"]["binding_id"])?;
    let invocation = json!([
        adapter,
        binding,
        event["agent"]["instance_id"],
        session,
        call
    ]);
    let invocation_id = format!("{:x}", Sha256::digest(invocation.to_string().as_bytes()));
    let body = serde_json::to_vec(&json!({
        "command": command,
        "cwd": cwd,
        "agent_type": adapter,
        "invocation_id": invocation_id,
    }))
    .map_err(|_| "invalid_shell_invocation")?;

    let timeout_ms = deadline
        .saturating_duration_since(Instant::now())
        .as_millis()
        .min(u32::MAX as u128);
    if timeout_ms == 0 {
        return Err("deadline_exceeded");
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
            cwd,
            environment: std::env::vars_os().collect(),
        },
        &body,
        Limits {
            input_bytes: aw_provider::MAX_MESSAGE_BYTES,
            stdout_bytes: 4096,
            stderr_bytes: 65536,
        },
        deadline,
        &AtomicBool::new(false),
    )
    .map_err(|error| match error {
        aw_exec::Error::DeadlineExceeded => "deadline_exceeded",
        _ => "shell_prepare_transport_error",
    })?;
    match prepared.status.code() {
        Some(0) => {}
        // prepare-shell uses EX_IOERR only when a blocked call's receipt could not be confirmed.
        Some(74) => return Err("shell_denial_receipt_failed"),
        _ => return Err("shell_prepare_rejected"),
    }
    let prepared: PreparedShell =
        serde_json::from_slice(&prepared.stdout).map_err(|_| "invalid_shell_handoff")?;
    if prepared.decision_id.is_empty()
        || prepared.decision_id.len() > 256
        || !prepared
            .decision_id
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
    {
        return Err("invalid_shell_handoff");
    }
    let launcher = [
        cli.to_str().ok_or("invalid_shell_launcher")?,
        "--socket",
        socket.to_str().ok_or("invalid_shell_launcher")?,
        "sandbox",
        "execute-shell",
        &prepared.decision_id,
    ]
    .map(shell_quote)
    .join(" ");
    input.insert("command".into(), json!(launcher));
    Ok(Map::from_iter([
        ("input_digest".into(), request["input_digest"].clone()),
        (
            "effects".into(),
            json!([{"type":"replace_input","input":input,"reason_code":"sandbox_shell"}]),
        ),
    ]))
}

fn identifier(value: &Value) -> Result<&str, &'static str> {
    value
        .as_str()
        .filter(|value| !value.is_empty())
        .ok_or("missing_shell_identity")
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
