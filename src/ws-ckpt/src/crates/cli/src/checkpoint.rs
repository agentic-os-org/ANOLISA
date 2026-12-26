//! Checkpoint JSON output. Never refresh a caller's generation on write.

use std::io::{self, IsTerminal, Read};

use anyhow::{Context, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use ws_ckpt_common::{
    ErrorCode, GuardedCheckpointEvidenceV2, GuardedCheckpointOutcomeV2, Request, Response,
    WorkspaceGenerationTokenV2, GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2,
};

use super::{
    configured_peer_uid, effective_uid, execute_checkpoint_request, generate_auto_id,
    resolve_workspace_arg, send_request, IpcFailure,
};

const SCHEMA: &str = "ws-ckpt.checkpoint.v1";

// A clap rejection has no parsed command. Only inspect standalone flags
// before the option terminator and leave guarded diagnostics unchanged.
pub(super) fn ordinary_json_requested() -> bool {
    let mut args = std::env::args_os().skip(1);
    if !args.next().is_some_and(|arg| arg == "checkpoint") {
        return false;
    }
    let mut json = false;
    for arg in args.take_while(|arg| arg != "--") {
        if arg == "--guarded" {
            return false;
        }
        json |= arg == "--json";
    }
    json
}

pub(super) fn prepare(workspace: &str, metadata: Option<&str>) -> Result<String> {
    if let Some(s) = metadata {
        serde_json::from_str::<Value>(s).context("invalid JSON in --metadata")?;
    }
    resolve_workspace_arg(workspace)
}

fn failure(unknown: bool, code: &str, message: &str) -> Value {
    json!({
        "schema": SCHEMA,
        "status": if unknown { "unknown" } else { "known_no_effect" },
        "created": if unknown { None } else { Some(false) },
        "code": code, "message": message,
    })
}

pub(super) fn preflight_failure(message: &str) -> Value {
    failure(false, "PreflightFailed", message)
}

pub(super) async fn ordinary_json(
    workspace: Result<String>,
    explicit_id: Option<String>,
    message: Option<String>,
    metadata: Option<String>,
) -> Value {
    let (workspace, uid) = match workspace.and_then(|w| Ok((w, configured_peer_uid()?))) {
        Ok(inputs) => inputs,
        Err(error) => return preflight_failure(&format!("{error:#}")),
    };
    let reply = execute_checkpoint_request(
        workspace,
        explicit_id,
        message,
        metadata,
        generate_auto_id,
        |request| async move { send_request(&request, uid).await },
    )
    .await;
    match reply {
        Ok((Request::Checkpoint { id, .. }, Response::CheckpointOk { snapshot_id }))
            if id == snapshot_id =>
        {
            json!({"schema":SCHEMA, "status":"succeeded", "created":true, "snapshot_id":snapshot_id})
        }
        Ok((_, Response::CheckpointSkipped { reason })) => {
            json!({"schema":SCHEMA, "status":"skipped", "created":false, "reason":reason})
        }
        Ok((_, Response::Error { code, message })) => {
            // These rejections precede snapshot creation. Auto-init may already
            // have run, and other errors can follow a backend write.
            let rejected = matches!(
                code,
                ErrorCode::SnapshotAlreadyExists
                    | ErrorCode::WorkspaceNotFound
                    | ErrorCode::InvalidPath
                    | ErrorCode::WriteLockConflict
                    | ErrorCode::DiskSpaceInsufficient
                    | ErrorCode::PermissionDenied
            );
            failure(!rejected, &format!("{code:?}"), &message)
        }
        Err(error) => failure(
            matches!(error, IpcFailure::PossiblyApplied(_)),
            "IpcError",
            &format!("{:#}", error.into_error()),
        ),
        _ => failure(true, "UnexpectedResponse", "unexpected checkpoint response"),
    }
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Operation {
    ws_id: String,
    generation: WorkspaceGenerationTokenV2,
    checkpoint_id: String,
    operation_digest: [u8; 32],
    message: Option<String>,
    metadata: Option<Value>,
}

impl Operation {
    fn read(workspace: &str, input: impl Read) -> Result<Self> {
        const LIMIT: u64 = 4096;
        let mut bytes = Vec::new();
        input.take(LIMIT + 1).read_to_end(&mut bytes)?;
        anyhow::ensure!(
            bytes.len() as u64 <= LIMIT,
            "operation exceeds {LIMIT} bytes"
        );
        let op: Self = serde_json::from_slice(&bytes).context("invalid checkpoint operation")?;
        anyhow::ensure!(workspace == op.ws_id, "workspace ID mismatch");
        Ok(op)
    }

    fn matches(&self, evidence: &GuardedCheckpointEvidenceV2, uid: u32) -> bool {
        evidence.ws_id == self.ws_id
            && evidence.generation == self.generation
            && evidence.checkpoint_id == self.checkpoint_id
            && evidence.operation_digest == self.operation_digest
            && evidence.caller_uid == uid
            && match &evidence.outcome {
                GuardedCheckpointOutcomeV2::Created { snapshot_id } => {
                    *snapshot_id == self.checkpoint_id
                }
                GuardedCheckpointOutcomeV2::Skipped { .. } => true,
            }
    }

    fn request(&self, result: bool) -> Request {
        if result {
            Request::CheckpointEvidenceV2 {
                ws_id: self.ws_id.clone(),
                expected_generation: self.generation,
                checkpoint_id: self.checkpoint_id.clone(),
                operation_digest: self.operation_digest,
            }
        } else {
            Request::GuardedCheckpointV2 {
                ws_id: self.ws_id.clone(),
                expected_generation: self.generation,
                checkpoint_id: self.checkpoint_id.clone(),
                operation_digest: self.operation_digest,
                message: self.message.clone(),
                metadata: self.metadata.as_ref().map(Value::to_string),
                pin: false,
            }
        }
    }
}

pub(super) fn succeeded(output: &Value) -> bool {
    matches!(
        output["status"].as_str(),
        Some("compatible" | "succeeded" | "skipped" | "result")
    )
}

pub(super) async fn run_json(workspace: &str, check: bool, result: bool) -> Value {
    let mut output = execute(workspace, check, result)
        .await
        .unwrap_or_else(|error| {
            json!({"status": if check || result {"error"} else {"known_no_effect"},
               "code":"PreflightFailed", "message":format!("{error:#}")})
        });
    output["schema"] = json!(SCHEMA);
    output
}

async fn execute(workspace: &str, check: bool, result: bool) -> Result<Value> {
    let resolved_workspace;
    let workspace = if check {
        resolved_workspace = super::resolve_guarded_registration_arg(workspace)?;
        resolved_workspace.as_str()
    } else {
        workspace
    };
    let uid = effective_uid()?;
    let operation = if check {
        None
    } else {
        anyhow::ensure!(
            !io::stdin().is_terminal(),
            "read the checkpoint operation from stdin"
        );
        Some(Operation::read(workspace, io::stdin().lock())?)
    };
    let request = match &operation {
        None => Request::WorkspaceIdentityV2 {
            registration_path: workspace.to_owned(),
        },
        Some(op) => op.request(result),
    };
    let no_effect = if check || result {
        "error"
    } else {
        "known_no_effect"
    };
    let uncertain = if check || result { "error" } else { "unknown" };
    Ok(match send_request(&request, Some(uid)).await {
        Ok(Response::WorkspaceIdentityV2Ok {
            protocol_version,
            ws_id,
            registered_path,
            generation,
        }) if check
            && protocol_version == GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2
            && registered_path == workspace =>
        {
            json!({"status":"compatible", "ws_id":ws_id, "registered_path":registered_path, "generation":generation})
        }
        Ok(Response::GuardedCheckpointV2Ok { evidence })
            if !result
                && operation
                    .as_ref()
                    .is_some_and(|op| op.matches(&evidence, uid)) =>
        {
            json!({"status":"succeeded", "evidence":evidence})
        }
        Ok(Response::CheckpointEvidenceV2Ok { evidence })
            if result
                && operation
                    .as_ref()
                    .is_some_and(|op| evidence.as_ref().is_none_or(|e| op.matches(e, uid))) =>
        {
            json!({"status":"result", "evidence":evidence})
        }
        Ok(Response::GuardedCheckpointV2Rejected { code, message }) => {
            json!({"status":no_effect,"code":format!("{code:?}"),"message":message})
        }
        Ok(Response::Error { code, message }) => {
            json!({"status":uncertain,"code":format!("{code:?}"),"message":message})
        }
        Err(error) => {
            let status = if matches!(error, IpcFailure::PossiblyApplied(_)) {
                uncertain
            } else {
                no_effect
            };
            json!({"status":status,"code":"IpcError","message":format!("{:#}", error.into_error())})
        }
        _ => {
            json!({"status":uncertain, "code":"UnexpectedResponse","message":"unexpected guarded checkpoint response"})
        }
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use clap::Parser;

    #[test]
    fn ordinary_json_accepts_checkpoint_arguments() {
        for flags in [
            &["--json"][..],
            &["--json", "-s", "one", "-m", "msg", "--metadata", "{}"],
            &["--id", "one", "--json"],
        ] {
            let cli = crate::Cli::try_parse_from(
                ["ws-ckpt", "checkpoint", "-w", "ws-123456"]
                    .into_iter()
                    .chain(flags.iter().copied()),
            )
            .unwrap();
            assert!(matches!(
                cli.command,
                crate::Commands::Checkpoint {
                    json: true,
                    guarded: false,
                    ..
                }
            ));
        }
    }

    #[test]
    fn guarded_requires_json_and_cannot_mix_with_ordinary_flags() {
        for flags in [
            &["--guarded"][..],
            &["--json", "--check"],
            &["--json", "--result"],
            &["--result"],
            &["--check"],
            &["--guarded", "--json", "--check", "--result"],
            &["--guarded", "--json", "--snapshot", "s"],
        ] {
            assert!(crate::Cli::try_parse_from(
                ["ws-ckpt", "checkpoint", "-w", "ws-123456"]
                    .into_iter()
                    .chain(flags.iter().copied())
            )
            .is_err());
        }
    }

    #[test]
    fn creation_and_evidence_use_the_original_identity() {
        let input = json!({"ws_id":"ws-123456", "generation":vec![7u8;32],
            "checkpoint_id":"one", "operation_digest":vec![3u8;32]})
        .to_string();
        let op = Operation::read("ws-123456", input.as_bytes()).unwrap();
        assert!(Operation::read("ws-654321", input.as_bytes()).is_err());
        assert!(Operation::read("ws-123456", &[b' '; 4097][..]).is_err());
        for request in [op.request(false), op.request(true)] {
            match request {
                Request::GuardedCheckpointV2 {
                    expected_generation,
                    operation_digest,
                    ..
                }
                | Request::CheckpointEvidenceV2 {
                    expected_generation,
                    operation_digest,
                    ..
                } => {
                    assert_eq!(expected_generation.as_bytes(), &[7; 32]);
                    assert_eq!(operation_digest, [3; 32]);
                }
                _ => panic!("unexpected request"),
            }
        }
    }
}
