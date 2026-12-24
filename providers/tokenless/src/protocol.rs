//! Tokenless Protocol v2 wire profiles and bounded CLI transport.

use crate::{pretool, profile_cache::Cache};
use aw_exec::{CommandSpec, Limits};
use aw_provider::MAX_MESSAGE_BYTES;
use serde::{Deserialize, Serialize};
use serde_json::{json, Value};
use std::{path::Path, sync::atomic::AtomicBool, time::Instant};

const VERSION: u8 = 2;

#[derive(Clone, Copy, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
pub(super) enum Profile {
    LosslessPostTool,
    Baseline,
}

impl Profile {
    fn capabilities(self, rewrite: bool) -> PreToolCapabilities {
        PreToolCapabilities {
            replace_arguments: rewrite,
            block_and_suggest: !rewrite,
            post_tool_replacement: match self {
                Self::LosslessPostTool => Some(PostToolReplacement::LosslessOnly),
                Self::Baseline => None,
            },
        }
    }
}

#[derive(Serialize)]
#[serde(rename_all = "snake_case")]
enum PostToolReplacement {
    LosslessOnly,
}

#[derive(Serialize)]
struct PreToolCapabilities {
    replace_arguments: bool,
    block_and_suggest: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    post_tool_replacement: Option<PostToolReplacement>,
}

#[derive(Serialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum Recovery {
    None,
}

#[derive(Serialize)]
struct PostToolCapabilities {
    replace_output: bool,
    replace_with_text: bool,
    recovery: Recovery,
}

#[derive(Serialize)]
struct PreTool<'a> {
    tool_name: &'a Value,
    arguments: &'a Value,
    command_field: &'static str,
    capabilities: PreToolCapabilities,
}

#[derive(Serialize)]
struct PostTool<'a> {
    result_kind: &'static str,
    tool_name: &'a Value,
    content: &'a Value,
    status: &'a Value,
    content_origin: &'a Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    command: Option<&'a Value>,
    output_optimization: &'static str,
    capabilities: PostToolCapabilities,
}

#[derive(Clone, Copy, Deserialize, PartialEq, Serialize)]
#[serde(rename_all = "snake_case")]
enum Operation {
    PreTool,
    PostTool,
}

#[derive(Serialize)]
struct Envelope<'a, T> {
    protocol_version: u8,
    operation: Operation,
    attribution: &'a Value,
    input: T,
}

#[derive(Deserialize)]
struct Response {
    protocol_version: u8,
    operation: Operation,
    attribution: Value,
    result: Value,
}

pub(super) struct Session {
    command: CommandSpec,
    attribution: Value,
    deadline: Instant,
}

impl Session {
    pub(super) fn new(
        event: &Value,
        cli: &Path,
        data: &Path,
        deadline: Instant,
    ) -> Result<Self, &'static str> {
        let mut attribution = json!({"agent_id":event["agent"]["binding_id"]});
        for (key, value) in [
            ("session_id", &event["session_id"]),
            ("tool_use_id", &event["tool"]["call_id"]),
        ] {
            if !value.is_null() {
                attribution[key] = value.clone();
            }
        }
        let mut environment: std::collections::BTreeMap<_, _> = std::env::vars_os().collect();
        environment.insert("TOKENLESS_DATA_DIR".into(), data.as_os_str().into());
        Ok(Self {
            command: CommandSpec {
                program: cli.into(),
                args: vec!["compress".into()],
                cwd: std::env::current_dir().map_err(|_| "cli_context_error")?,
                environment,
            },
            attribution,
            deadline,
        })
    }

    pub(super) fn pre_tool(
        &self,
        request: &Value,
        rewrite: bool,
        data: &Path,
    ) -> Result<Value, &'static str> {
        let cache = Cache::new(&self.command.program, data);
        let tool = &request["event"]["tool"];
        let compress = |profile: Profile| {
            self.compress(
                Operation::PreTool,
                PreTool {
                    tool_name: &tool["name"],
                    arguments: &tool["input"],
                    command_field: "command",
                    capabilities: profile.capabilities(rewrite),
                },
            )
        };
        let profile = cache.confirmed().unwrap_or(Profile::LosslessPostTool);
        match compress(profile) {
            Err(Failure::Rejected) if profile == Profile::LosslessPostTool => {}
            result => return pretool::reply(request, &result.map_err(Failure::code)?, rewrite),
        }

        let result = compress(Profile::Baseline).map_err(|error| match error {
            Failure::InvalidResponse => "cli_failed",
            other => other.code(),
        })?;
        let reply = pretool::reply(request, &result, rewrite).map_err(|_| "cli_failed")?;
        cache.remember(Profile::Baseline);
        Ok(reply)
    }

    pub(super) fn post_tool(
        &self,
        tool: &Value,
        optimization: &'static str,
    ) -> Result<Value, &'static str> {
        let projection = &tool["result_projection"];
        self.compress(
            Operation::PostTool,
            PostTool {
                result_kind: "tool",
                tool_name: &tool["name"],
                content: &projection["text"],
                status: &projection["status"],
                content_origin: &projection["content_origin"],
                command: projection.get("command"),
                output_optimization: optimization,
                capabilities: PostToolCapabilities {
                    replace_output: true,
                    replace_with_text: true,
                    recovery: Recovery::None,
                },
            },
        )
        .map_err(Failure::code)
    }

    fn compress(&self, operation: Operation, input: impl Serialize) -> Result<Value, Failure> {
        let input = serde_json::to_vec(&Envelope {
            protocol_version: VERSION,
            operation,
            attribution: &self.attribution,
            input,
        })
        .map_err(|_| Failure::Other("invalid_compression_input"))?;
        self.deadline
            .checked_duration_since(Instant::now())
            .filter(|time| !time.is_zero())
            .ok_or(Failure::Other("deadline_exceeded"))?;
        let output = aw_exec::run(
            &self.command,
            &input,
            Limits {
                input_bytes: MAX_MESSAGE_BYTES,
                stdout_bytes: MAX_MESSAGE_BYTES,
                stderr_bytes: 65536,
            },
            self.deadline,
            &AtomicBool::new(false),
        )
        .map_err(|error| {
            Failure::Other(match error {
                aw_exec::Error::DeadlineExceeded => "deadline_exceeded",
                aw_exec::Error::OutputLimit { .. } => "cli_output_limit",
                _ => "cli_transport_error",
            })
        })?;
        match output.status.code() {
            Some(0) => {}
            // compress rejects a structurally invalid request before dispatch.
            Some(2) => return Err(Failure::Rejected),
            _ => return Err(Failure::Other("cli_failed")),
        }
        let response: Response =
            serde_json::from_slice(&output.stdout).map_err(|_| Failure::InvalidResponse)?;
        if response.protocol_version != VERSION
            || response.operation != operation
            || response.attribution != self.attribution
        {
            return Err(Failure::InvalidResponse);
        }
        Ok(response.result)
    }
}

enum Failure {
    Rejected,
    InvalidResponse,
    Other(&'static str),
}

impl Failure {
    fn code(self) -> &'static str {
        match self {
            Self::InvalidResponse => "invalid_compression_result",
            Self::Rejected => "cli_failed",
            Self::Other(code) => code,
        }
    }
}
