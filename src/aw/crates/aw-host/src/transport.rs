//! Execute one protocol exchange without assigning scheduling or policy authority.

use crate::{CallRecord, Failure, NativeOutput, ProcessOutput, Provider, ProviderKind, StepOutput};
use aw_config::MAX_DECISION_BYTES;
use aw_exec::CleanupMode;
use aw_provider::{Error::Invalid, Protocol, Reply, Request};
use serde_json::{json, Value};
use std::{
    collections::BTreeMap,
    ffi::OsString,
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

pub(crate) struct Exchange {
    pub record: CallRecord,
    pub result: Result<Reply, Failure>,
}

pub(crate) use aw_exec::check_active as check;

pub(crate) struct Transport<'a> {
    pub protocol: &'a Protocol,
    pub provider: &'a Provider,
    pub deadline: Instant,
    pub cancelled: &'a AtomicBool,
}

impl Transport<'_> {
    pub fn native(
        &self,
        mut record: CallRecord,
        input: &[u8],
        environment: Option<&BTreeMap<OsString, OsString>>,
    ) -> (CallRecord, Result<StepOutput, Failure>) {
        let started = Instant::now();
        let result = (|| {
            check(self.deadline, self.cancelled)?;
            let override_command = environment
                .map(|environment| {
                    validate_native_environment(environment)?;
                    let mut command = self.provider.command.clone();
                    command.environment = environment.clone();
                    Ok::<_, Failure>(command)
                })
                .transpose()?;
            let output = aw_exec::run(
                override_command.as_ref().unwrap_or(&self.provider.command),
                input,
                self.provider.limits,
                self.deadline,
                self.cancelled,
            )?;
            record.process = Some(ProcessOutput {
                status: output.status,
                stderr: output.stderr.clone(),
                stdout_bytes: output.stdout.len(),
                input_bytes_written: output.input_bytes_written,
            });
            check(self.deadline, self.cancelled)?;
            // Native hooks may deliberately ignore stdin or use a nonzero exit as
            // their host protocol. Neither condition becomes a Provider failure.
            Ok(StepOutput::Native(NativeOutput {
                stdout: output.stdout,
                stderr: output.stderr,
                status: output.status,
            }))
        })();
        record.elapsed = started.elapsed();
        (record, result)
    }

    pub fn exchange(
        &self,
        record: CallRecord,
        build: impl FnOnce(u64) -> Result<Request, aw_provider::Error>,
    ) -> Exchange {
        self.exchange_with_reason(record, build, None)
    }

    pub fn exchange_with_reason(
        &self,
        mut record: CallRecord,
        build: impl FnOnce(u64) -> Result<Request, aw_provider::Error>,
        reason_code: Option<&str>,
    ) -> Exchange {
        let started = Instant::now();
        let mut process_started = false;
        let result = (|| {
            check(self.deadline, self.cancelled)?;
            let budget_ms =
                remaining_millis(self.deadline.saturating_duration_since(Instant::now()))?;
            let request = build(budget_ms)?;
            let decision = self.provider.kind == ProviderKind::DecisionHook;
            let hook = decision || self.provider.kind == ProviderKind::BooleanHook;
            let input = request.wire_bytes(hook)?;
            check(self.deadline, self.cancelled)?;
            let cleanup = if hook {
                CleanupMode::Immediate
            } else {
                CleanupMode::Cooperative
            };
            let output = aw_exec::run_observed(
                &self.provider.command,
                &input,
                self.provider.limits,
                self.deadline,
                self.cancelled,
                cleanup,
                || process_started = true,
            )
            .map_err(|error| match error {
                // Oversized command replies follow the same policy as malformed JSON.
                aw_exec::Error::OutputLimit { .. } if decision => {
                    Failure::Protocol(Invalid("hook output limit exceeded"))
                }
                other => Failure::Transport(other),
            })?;
            let version_mismatch = record.method == crate::Method::Describe
                && output.stdout.is_empty()
                && std::str::from_utf8(&output.stderr).is_ok_and(|stderr| {
                    stderr
                        .trim_end()
                        .ends_with("invalid AW Provider contract: request schema mismatch")
                });
            let process = record.process.insert(ProcessOutput {
                status: output.status,
                stderr: output.stderr,
                stdout_bytes: output.stdout.len(),
                input_bytes_written: output.input_bytes_written,
            });
            check(self.deadline, self.cancelled)?;
            let exit_block = decision && output.status.code() == Some(2);
            if !output.status.success() && !exit_block {
                if version_mismatch {
                    // Released Providers rejected unsupported versions before writing a response.
                    return Err(Failure::Protocol(aw_provider::Error::VersionMismatch));
                }
                return Err(Failure::Exit);
            }
            if output.input_bytes_written != input.len() {
                return Err(Failure::IncompleteInput);
            }
            let response = if hook {
                let effects = hook_effects(
                    &request,
                    &output.stdout,
                    decision,
                    exit_block.then_some(process.stderr.as_slice()),
                    reason_code,
                )?;
                serde_json::to_vec(&json!({"api_version":aw_provider::VERSION,
                    "request_id":request.as_value()["request_id"],"status":"ok",
                    "input_digest":request.as_value()["input_digest"],"effects":effects}))
                .map_err(|_| aw_provider::Error::Invalid("hook response encoding failed"))?
            } else {
                output.stdout
            };
            let reply = self.protocol.check_response(&request, &response);
            // A late validation result cannot restore an expired or cancelled call.
            check(self.deadline, self.cancelled)?;
            Ok(reply?)
        })();
        record.elapsed = started.elapsed();
        record.provider_execution_failed = process_started && result.is_err();
        Exchange { record, result }
    }
}

fn hook_effects(
    request: &Request,
    stdout: &[u8],
    decision: bool,
    block_stderr: Option<&[u8]>,
    reason_code: Option<&str>,
) -> Result<Vec<Value>, Failure> {
    let allowed = request.as_value()["allowed_effects"]
        .as_array()
        .ok_or(Invalid("missing admitted hook effects"))?;
    let effect = |kind: &Value| {
        let mut effect = json!({"type":kind});
        if let Some(code) = reason_code {
            effect["reason_code"] = json!(code);
        }
        effect
    };
    let silent = stdout.iter().all(u8::is_ascii_whitespace);
    let mut block = effect(&json!("block"));
    if let Some(stderr) = block_stderr {
        if !silent || stderr.len() > MAX_DECISION_BYTES {
            return Err(Failure::Exit);
        }
        let text = std::str::from_utf8(stderr)
            .map_err(|_| Failure::Exit)?
            .trim();
        if !text.is_empty() {
            block["text"] = json!(text);
        }
    } else if decision && silent {
        return Ok(vec![]);
    } else {
        let reply = if decision {
            aw_provider::decode_json(stdout)?
        } else {
            Value::Bool(
                serde_json::from_slice(stdout).map_err(|_| Invalid("expected one JSON boolean"))?,
            )
        };
        match reply {
            Value::Bool(false) => return Ok(vec![]),
            Value::Bool(true) => return Ok(allowed.iter().map(effect).collect()),
            Value::Object(mut fields) => {
                match fields.remove("decision").as_ref().and_then(Value::as_str) {
                    Some("allow") if fields.is_empty() => return Ok(vec![]),
                    Some("block") => {}
                    _ => return Err(Invalid("invalid command hook decision").into()),
                }
                if let Some(reason) = fields.remove("reason") {
                    if !reason.as_str().is_some_and(|s| !s.trim().is_empty()) {
                        return Err(Invalid("expected a nonempty block reason").into());
                    }
                    block["text"] = reason;
                }
                // Protocol::check_response validates the code and the admitted effects.
                if let Some(code) = fields.remove("reason_code") {
                    block["reason_code"] = code;
                }
                if !fields.is_empty() {
                    return Err(Invalid("unknown command hook field").into());
                }
            }
            _ => return Err(Invalid("expected a boolean or command hook decision").into()),
        }
    }
    Ok(vec![block])
}

fn validate_native_environment(environment: &BTreeMap<OsString, OsString>) -> Result<(), Failure> {
    if environment.len() > 4096 {
        return Err(Failure::NativeEnvironment("entry limit"));
    }
    let mut bytes = 0usize;
    for (key, value) in environment {
        let key = key.as_encoded_bytes();
        let value = value.as_encoded_bytes();
        if key.is_empty() || key.contains(&b'=') || key.contains(&0) || value.contains(&0) {
            return Err(Failure::NativeEnvironment("invalid entry"));
        }
        bytes = bytes
            .checked_add(key.len())
            .and_then(|n| n.checked_add(value.len()))
            .and_then(|n| n.checked_add(2))
            .ok_or(Failure::NativeEnvironment("byte limit"))?;
        if bytes > crate::MAX_NATIVE_ENVIRONMENT_BYTES {
            return Err(Failure::NativeEnvironment("byte limit"));
        }
    }
    Ok(())
}

fn remaining_millis(remaining: Duration) -> Result<u64, aw_exec::Error> {
    if remaining.is_zero() {
        return Err(aw_exec::Error::DeadlineExceeded);
    }
    // The protocol uses integer milliseconds; transport still enforces the exact
    // Instant, so rounding up never extends the actual execution deadline.
    Ok(remaining.as_nanos().div_ceil(1_000_000) as u64)
}

#[cfg(test)]
mod tests {
    use super::remaining_millis;
    use std::time::Duration;

    #[test]
    fn positive_submillisecond_budget_is_not_expired() {
        assert!(remaining_millis(Duration::ZERO).is_err());
        for (nanoseconds, milliseconds) in [(1, 1), (999_999, 1), (1_000_000, 1), (1_000_001, 2)] {
            assert_eq!(
                remaining_millis(Duration::from_nanos(nanoseconds)).unwrap(),
                milliseconds
            );
        }
    }
}
