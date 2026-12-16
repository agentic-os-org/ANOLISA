//! Guarded checkpoint JSON boundary. Never refresh a caller's generation on write.

use std::io::{self, IsTerminal, Read};

use anyhow::{Context, Result};
use serde::Deserialize;
use serde_json::{json, Value};
use ws_ckpt_common::{
    GuardedCheckpointEvidenceV2, GuardedCheckpointOutcomeV2, Request, Response,
    WorkspaceGenerationTokenV2, GUARDED_CHECKPOINT_PROTOCOL_VERSION_V2,
};

use super::{effective_uid, send_request, IpcFailure};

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
        Some("compatible" | "succeeded" | "result")
    )
}

pub(super) async fn run_json(workspace: &str, check: bool, result: bool) -> Value {
    let mut output = execute(workspace, check, result)
        .await
        .unwrap_or_else(|error| {
            json!({"status": if check || result {"error"} else {"known_no_effect"},
               "code":"PreflightFailed", "message":format!("{error:#}")})
        });
    output["schema"] = json!("ws-ckpt.checkpoint.v1");
    output
}

async fn execute(workspace: &str, check: bool, result: bool) -> Result<Value> {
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
    fn guarded_requires_json_and_cannot_mix_with_ordinary_flags() {
        for flags in [
            &["--guarded"][..],
            &["--json"],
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
