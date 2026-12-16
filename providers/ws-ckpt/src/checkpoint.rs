//! Bind each submission to one live generation and reconcile only its exact evidence.

use std::{
    fs,
    os::unix::fs::MetadataExt,
    path::Path,
    process::{Output, Stdio},
    time::Duration,
};

use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use sha2::{Digest, Sha256};
use tokio::{
    io::AsyncWriteExt,
    process::Command,
    time::{timeout_at, Instant},
};

const MESSAGE: &str = "AW input.submit";
pub(super) const CONFIRMATION_REQUIRED: &str = "checkpoint_workspace_confirmation_required";

#[derive(Clone, Debug, Deserialize, PartialEq, Eq, Serialize)]
#[serde(deny_unknown_fields)]
pub(super) struct ConfirmedWorkspace {
    pub(super) ws_id: String,
    registered_path: String,
    device: u64,
    inode: u64,
    change_time: [i64; 2],
}

impl ConfirmedWorkspace {
    pub(super) fn registered_path(&self) -> &Path {
        Path::new(&self.registered_path)
    }

    pub(super) async fn read(
        cli: &Path,
        workspace: &str,
        deadline: Instant,
    ) -> Result<Self, &'static str> {
        let args = ["status", "--workspace", workspace, "--format", "json"];
        let output = match invoke(cli, &args, None, deadline).await {
            Ok(output) if output.status.success() => output,
            Err(CliError::Execution) => return Err("checkpoint_cli_unavailable"),
            Err(CliError::Timeout) => return Err("checkpoint_workspace_check_timeout"),
            Ok(_) => return Err(CONFIRMATION_REQUIRED),
        };
        let report: Value = serde_json::from_slice(&output.stdout)
            .map_err(|_| "checkpoint_workspace_status_invalid")?;
        let Some([entry]) = report["workspaces"].as_array().map(Vec::as_slice) else {
            return Err("checkpoint_workspace_status_invalid");
        };
        let ws_id = entry["ws_id"]
            .as_str()
            .filter(|id| {
                id.starts_with("ws-")
                    && id
                        .bytes()
                        .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-')
            })
            .ok_or("checkpoint_workspace_status_invalid")?;
        let path = entry["path"]
            .as_str()
            .filter(|path| Path::new(path).is_absolute())
            .ok_or("checkpoint_workspace_status_invalid")?;
        Self::from_link(ws_id, path)
    }

    fn from_link(ws_id: &str, path: &str) -> Result<Self, &'static str> {
        // Check the registration link itself. Rollback replaces the subvolume
        // it points to, while recover followed by init recreates the link.
        let link = fs::symlink_metadata(path).map_err(|_| CONFIRMATION_REQUIRED)?;
        if !link.file_type().is_symlink() {
            return Err(CONFIRMATION_REQUIRED);
        }
        Ok(Self {
            ws_id: ws_id.to_owned(),
            registered_path: path.to_owned(),
            device: link.dev(),
            inode: link.ino(),
            change_time: [link.ctime(), link.ctime_nsec()],
        })
    }
}

pub(super) fn ensure_outside_workspace(cwd: &Path, workspace: &Path) -> Result<(), &'static str> {
    // AW starts the Provider in the Agent binding's directory. Compare the
    // actual paths because ws-ckpt can replace the workspace with a managed link.
    let cwd = cwd
        .canonicalize()
        .map_err(|_| "checkpoint_cwd_unavailable")?;
    let workspace = workspace
        .canonicalize()
        .map_err(|_| "checkpoint_workspace_path_unavailable")?;
    if cwd.starts_with(workspace) {
        return Err("checkpoint_cwd_inside_workspace");
    }
    Ok(())
}

const SCHEMA: &str = "ws-ckpt.checkpoint.v1";
const CAPACITY: &str = "checkpoint_evidence_capacity_reached";

fn rejection(reply: &Value) -> &'static str {
    match reply["code"].as_str() {
        Some("WorkspaceNotFound" | "InvalidRegistrationPath" | "GenerationMismatch") => {
            CONFIRMATION_REQUIRED
        }
        Some("EvidenceCapacityReached") => CAPACITY,
        Some("WriteLockConflict") => "checkpoint_workspace_busy",
        Some("InsufficientSpace") => "checkpoint_insufficient_space",
        _ => "checkpoint_guarded_rejected",
    }
}

pub(super) async fn run(
    cli: &Path,
    saved: &ConfirmedWorkspace,
    checkpoint_id: &str,
    lookup_only: bool,
    deadline: Instant,
) -> Result<String, &'static str> {
    let check = [
        "checkpoint",
        "--guarded",
        "--json",
        "--workspace",
        &saved.registered_path,
        "--check",
    ];
    let output = invoke(cli, &check, None, deadline)
        .await
        .map_err(|err| match err {
            CliError::Execution => "checkpoint_cli_unavailable",
            CliError::Timeout => "checkpoint_workspace_check_timeout",
        })?;
    let identity: Value = serde_json::from_slice(&output.stdout)
        .ok()
        .filter(|v: &Value| v["schema"] == SCHEMA)
        .ok_or("checkpoint_guarded_unavailable")?;
    if !output.status.success() || identity["status"] != "compatible" {
        return Err(rejection(&identity));
    }
    // A recover/init between status and --check can reuse the ID. Validate
    // the original link again *after* obtaining the generation for this turn.
    if identity["ws_id"] != saved.ws_id
        || identity["registered_path"] != saved.registered_path
        || &ConfirmedWorkspace::from_link(&saved.ws_id, &saved.registered_path)? != saved
    {
        return Err(CONFIRMATION_REQUIRED);
    }
    let generation: [u8; 32] = serde_json::from_value(identity["generation"].clone())
        .map_err(|_| "checkpoint_workspace_status_invalid")?;
    let mut operation = json!({
        "ws_id":saved.ws_id, "generation":generation, "checkpoint_id":checkpoint_id,
        "message":MESSAGE, "metadata":{"auto":true,"source":"aw","event":"input.submit"}
    });
    let digest: [u8; 32] = Sha256::digest(operation.to_string().as_bytes()).into();
    operation["operation_digest"] = json!(digest);
    let input = operation.to_string();
    let mut args = vec![
        "checkpoint",
        "--guarded",
        "--json",
        "--workspace",
        &saved.ws_id,
    ];
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        return Err("checkpoint_budget_exhausted");
    }
    let create_deadline = deadline - (remaining / 3).min(Duration::from_secs(2));
    if !lookup_only {
        match invoke(cli, &args, Some(&input), create_deadline).await {
            Ok(output) => {
                if let Some(result) = outcome(&output, &operation, false) {
                    return result;
                }
            }
            Err(CliError::Execution) => return Err("checkpoint_cli_unavailable"),
            Err(CliError::Timeout) => {}
        }
    }

    // Never replay a write or use list to infer success after a lost reply.
    args.push("--result");
    invoke(cli, &args, Some(&input), deadline)
        .await
        .ok()
        .and_then(|output| outcome(&output, &operation, true))
        .unwrap_or(Err("checkpoint_unconfirmed"))
}

fn outcome(
    output: &Output,
    operation: &Value,
    lookup: bool,
) -> Option<Result<String, &'static str>> {
    let reply: Value = serde_json::from_slice(&output.stdout).ok()?;
    if reply["schema"] != SCHEMA {
        return None;
    }
    if !lookup && reply["status"] == "known_no_effect" {
        return Some(Err(rejection(&reply)));
    }
    let evidence = &reply["evidence"];
    if !output.status.success()
        || reply["status"] != if lookup { "result" } else { "succeeded" }
        || ["ws_id", "generation", "operation_digest", "checkpoint_id"]
            .iter()
            .any(|key| evidence[*key] != operation[*key])
    {
        return None;
    }
    let id = operation["checkpoint_id"].as_str()?;
    if evidence["outcome"]["Created"]["snapshot_id"] == id {
        let action = if lookup { "present" } else { "created" };
        Some(Ok(format!("checkpoint_{action}.{id}")))
    } else if evidence["outcome"]["Skipped"]["reason"].is_string() {
        Some(Ok("checkpoint_skipped".to_owned()))
    } else {
        None
    }
}

#[derive(Debug)]
enum CliError {
    Timeout,
    Execution,
}

async fn invoke(
    cli: &Path,
    args: &[&str],
    input: Option<&str>,
    deadline: Instant,
) -> Result<Output, CliError> {
    timeout_at(deadline, async {
        let mut child = Command::new(cli)
            .args(args)
            .kill_on_drop(true)
            .stdin(if input.is_some() {
                Stdio::piped()
            } else {
                Stdio::null()
            })
            .stdout(Stdio::piped())
            .stderr(Stdio::inherit())
            .spawn()?;
        if let Some(input) = input {
            let mut stdin = child
                .stdin
                .take()
                .ok_or_else(|| std::io::Error::other("missing stdin"))?;
            stdin.write_all(input.as_bytes()).await?;
        }
        child.wait_with_output().await
    })
    .await
    .map_err(|_| CliError::Timeout)?
    .map_err(|_| CliError::Execution)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::fs::{symlink, PermissionsExt};

    #[tokio::test]
    async fn lost_reply_uses_exact_evidence_without_replaying_or_listing() {
        let root = tempfile::tempdir().unwrap();
        let cli = root.path().join("ws-ckpt");
        let path = root.path().join("my project");
        symlink(root.path(), &path).unwrap();
        let workspace = ConfirmedWorkspace::from_link("ws-123456", path.to_str().unwrap()).unwrap();
        fs::write(
            &cli,
            r#"#!/usr/bin/env python3
import json, sys, pathlib
args = sys.argv[1:]
assert args[:4] == ["checkpoint","--guarded","--json","--workspace"]
op = pathlib.Path(__file__).with_name("op")
def reply(**kw):
    print(json.dumps(dict(schema="ws-ckpt.checkpoint.v1", **kw)))
if args[-1] == "--check":
    reply(status="compatible",ws_id="ws-123456",registered_path=args[4],generation=[9]*32)
elif args[-1] == "--result":
    data = json.load(sys.stdin)
    assert data == json.loads(op.read_text())
    data["outcome"] = {"Created":{"snapshot_id":data["checkpoint_id"]}}
    if data["checkpoint_id"] == "wrong":
        data["generation"] = [2]*32
    reply(status="result",evidence=data)
else:
    data = json.load(sys.stdin)
    assert data["generation"] == [9]*32
    with op.open("x") as f:
        json.dump(data,f)
    if data["checkpoint_id"] == "full":
        reply(status="known_no_effect",code="EvidenceCapacityReached")
    sys.exit(1)
"#,
        )
        .unwrap();
        fs::set_permissions(&cli, fs::Permissions::from_mode(0o700)).unwrap();
        for (id, expected) in [
            ("one", Ok("checkpoint_present.one")),
            ("wrong", Err("checkpoint_unconfirmed")),
            ("full", Err(CAPACITY)),
        ] {
            let result = run(
                &cli,
                &workspace,
                id,
                false,
                Instant::now() + Duration::from_secs(5),
            )
            .await;
            assert_eq!(result.as_deref().map_err(|err| *err), expected);
            fs::remove_file(root.path().join("op")).unwrap();
        }
    }
}
