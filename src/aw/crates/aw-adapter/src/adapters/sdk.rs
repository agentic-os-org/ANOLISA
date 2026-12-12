//! Public semantic callbacks for application-owned runtimes without a native dialect.

use crate::{Adapter, HookOutput, LaunchInput, NativeContext, NativeExit, PreparedLaunch, Result};
use aw_contracts::deployment::{SDK_ENTRYPOINT, SDK_PROTOCOL};
use serde::Deserialize;
use serde_json::{json, Value};
use std::sync::atomic::AtomicBool;

/// Versioned semantic ingress for application-owned callbacks.
pub(crate) struct Sdk;

#[derive(Deserialize)]
struct Envelope {
    api_version: Option<String>,
    session_id: String,
    #[serde(flatten)]
    event: Event,
}

#[derive(Deserialize)]
#[serde(tag = "event", deny_unknown_fields)]
enum Event {
    #[serde(rename = "compact.before")]
    Compact {
        compaction: Value,
        #[serde(rename = "compaction_context")]
        _context: Option<serde::de::IgnoredAny>,
        turn_id: Option<Value>,
    },
    #[serde(rename = "session.start")]
    SessionStart { session_epoch: Option<String> },
    #[serde(rename = "turn.stop")]
    TurnStop {
        turn_id: String,
        reason: String,
        #[serde(default)]
        attempt_id: Option<String>,
    },
    #[serde(rename = "session.end")]
    SessionEnd {
        reason: String,
        session_epoch: Option<String>,
    },
    #[serde(rename = "model.before_request")]
    ModelRequest {
        model_request: Value,
        turn_id: Option<String>,
    },
    #[serde(rename = "input.submit")]
    Input { turn_id: String, text: String },
    #[serde(rename = "tool.before", alias = "permission.request")]
    Before {
        #[serde(flatten)]
        approval: ApprovalInput,
        call_id: String,
        name: String,
        input: Value,
    },
    #[serde(rename = "tool.after")]
    After {
        call_id: String,
        name: String,
        input: Value,
        result: Value,
    },
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct ApprovalInput {
    raw_input_json: Option<String>,
    native_name: Option<String>,
    reason_code: Option<String>,
    reason: Option<String>,
    requested_permissions: Option<Value>,
    cwd: Option<String>,
}

fn identity(value: &str) -> Result<()> {
    if value.trim().is_empty() || value.len() > 512 || value.chars().any(char::is_control) {
        return Err("SDK semantic identities must be nonempty and at most 512 bytes".into());
    }
    Ok(())
}

impl Adapter for Sdk {
    fn post_permission(&self, entrypoint: &str) -> bool {
        entrypoint == SDK_ENTRYPOINT
    }

    fn prepare(&self, _: LaunchInput, _: &AtomicBool) -> Result<Box<dyn PreparedLaunch>> {
        Err("sdk requires application-owned registration and installed semantic callbacks".into())
    }

    fn normalize(&self, context: &NativeContext, event: &str, native: &Value) -> Result<Value> {
        let envelope: Envelope = serde_json::from_value(native.clone())?;
        if envelope.api_version.as_deref() != Some(SDK_PROTOCOL) || native["event"] != event {
            return Err("SDK semantic callback protocol or event differs from its route".into());
        }
        Self::normalize_envelope(envelope, context, "sdk", native)
    }

    fn reply(&self, blocked: bool) -> HookOutput {
        HookOutput {
            exit: NativeExit::Code(if blocked { 2 } else { 0 }),
            stdout: Vec::new(),
            stderr: Vec::new(),
        }
    }
}

/// Native senders share the SDK metadata contract. The route owns the adapter identity.
pub(super) fn model_request(
    binding: &NativeContext,
    adapter: &str,
    native: &Value,
) -> Result<Value> {
    if native["event"] != "model.before_request" || native.get("api_version").is_some() {
        return Err("invalid native model request envelope".into());
    }
    let envelope: Envelope = serde_json::from_value(native.clone())?;
    Sdk::normalize_envelope(envelope, binding, adapter, native)
}

impl Sdk {
    fn normalize_envelope(
        envelope: Envelope,
        context: &NativeContext,
        adapter: &str,
        native: &Value,
    ) -> Result<Value> {
        identity(&envelope.session_id)?;
        let mut output = json!({"name":native["event"],"session_id":envelope.session_id,
            "agent":{"adapter":adapter,"binding_id":context.target,"instance_id":context.instance_id},
            "native":native});
        match envelope.event {
            Event::Compact {
                compaction,
                turn_id,
                ..
            } => {
                super::lifecycle::compaction(&mut output, &compaction, turn_id.as_ref())?;
            }
            Event::SessionStart { session_epoch } => {
                if let Some(epoch) = session_epoch {
                    identity(&epoch)?;
                }
            }
            Event::TurnStop {
                turn_id,
                reason,
                attempt_id,
            } => {
                identity(&turn_id)?;
                super::lifecycle::reason(&reason)?;
                if let Some(attempt_id) = attempt_id {
                    identity(&attempt_id)?;
                }
                output["turn_id"] = json!(turn_id);
            }
            Event::SessionEnd {
                reason,
                session_epoch,
            } => {
                if let Some(epoch) = session_epoch {
                    identity(&epoch)?;
                }
                super::lifecycle::reason(&reason)?;
            }
            Event::ModelRequest {
                model_request,
                turn_id,
            } => {
                if let Some(turn) = turn_id {
                    identity(&turn)?;
                    output["turn_id"] = json!(turn);
                }
                identity(
                    model_request["request_id"]
                        .as_str()
                        .ok_or("missing request ID")?,
                )?;
                identity(model_request["model"].as_str().ok_or("missing model")?)?;
                output["model_request"] = model_request;
                output["native"] = json!({});
                // Reject malformed or private fields before reserving the attempt.
                aw_provider::Protocol::new()
                    .and_then(|protocol| protocol.validate_event(&output))
                    .map_err(|_| "invalid model request metadata")?;
            }
            Event::Input { turn_id, text } => {
                identity(&turn_id)?;
                output["turn_id"] = json!(turn_id);
                output["input"] = json!({"text":text});
            }
            event => {
                let (call_id, name, input, result) = match event {
                    Event::Before {
                        call_id,
                        name,
                        input,
                        approval,
                    } => {
                        let mut tool = json!({});
                        for (key, value) in [
                            ("reason", approval.reason),
                            ("reason_code", approval.reason_code),
                            ("raw_input_json", approval.raw_input_json),
                            ("native_name", approval.native_name),
                        ] {
                            if let Some(value) = value {
                                tool[key] = json!(value);
                            }
                        }
                        if let Some(value) = approval.requested_permissions {
                            tool["requested_permissions"] = value;
                        }
                        if native.get("cwd").is_some() {
                            tool["cwd"] = json!(approval.cwd);
                        }
                        output["tool"] = tool;
                        (call_id, name, input, Value::Null)
                    }
                    Event::After {
                        call_id,
                        name,
                        input,
                        result,
                    } => (call_id, name, input, result),
                    _ => unreachable!("non-tool events handled above"),
                };
                identity(&call_id)?;
                identity(&name)?;
                if !input.is_object() {
                    return Err("SDK semantic tool input must be an object".into());
                }
                let tool = &mut output["tool"];
                tool["call_id"] = json!(call_id);
                if tool.get("native_name").is_none() {
                    tool["native_name"] = json!(name);
                }
                tool["name"] = json!(name);
                tool["input"] = input;
                tool["result"] = result;
            }
        }
        Ok(output)
    }
}

pub(crate) fn validate_capabilities(
    capabilities: &aw_core::admission::AdapterCapabilities,
) -> Result<()> {
    let invalid_failure = capabilities.failure_actions.iter().any(|(event, actions)| {
        event != "tool.after"
            || !capabilities.events.contains_key("tool.after")
            || actions.iter().any(|action| action != "withhold_result")
    });
    if capabilities.version != SDK_PROTOCOL
        || invalid_failure
        || capabilities.events.iter().any(|(event, effects)| {
            aw_contracts::deployment::sdk_effects(event).is_none_or(|allowed| {
                effects
                    .iter()
                    .any(|effect| !allowed.contains(&effect.as_str()))
            })
        })
    {
        return Err("unsupported semantic SDK profile or effect".into());
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compaction_accepts_only_operation_metadata() {
        let context = NativeContext {
            target: "app".into(),
            instance_id: "owned".into(),
            cwd: "/tmp".into(),
        };
        let native = json!({"api_version":SDK_PROTOCOL,"event":"compact.before","session_id":"s",
            "turn_id":"t","compaction":{"id":"a","trigger":"manual","context_revision":"r"}});
        let event = Sdk.normalize(&context, "compact.before", &native).unwrap();
        assert_eq!(event["turn_id"], "t");
        assert_eq!(event["compaction"], native["compaction"]);
        assert_eq!(event["native"], json!({}));
        for (field, value) in [
            ("id", json!("")),
            ("trigger", json!("auto")),
            ("context_revision", json!(42)),
            ("history", json!(["private"])),
        ] {
            let mut invalid = native.clone();
            invalid["compaction"][field] = value;
            assert!(
                Sdk.normalize(&context, "compact.before", &invalid).is_err(),
                "{field}"
            );
        }
        let mut invalid = native;
        invalid["transcript_path"] = json!("/private");
        assert!(Sdk.normalize(&context, "compact.before", &invalid).is_err());
    }

    #[test]
    fn semantic_events_bind_server_identity_and_reject_private_fields() {
        let context = NativeContext {
            target: "app".into(),
            instance_id: "owned".into(),
            cwd: "/tmp".into(),
        };
        let before = json!({"api_version":"aw-hook-source/v1","event":"tool.before",
            "session_id":"session","call_id":"call","name":"bash","input":{"command":"true"}});
        let result = Sdk.normalize(&context, "tool.before", &before).unwrap();
        assert_eq!(result["agent"]["instance_id"], "owned");
        assert_eq!(result["tool"]["input"], before["input"]);
        for (field, value) in [
            ("instance_id", json!("foreign")),
            ("aw_source", json!("verified")),
            ("api_version", json!("v0")),
            ("call_id", json!("")),
            ("input", json!([])),
        ] {
            let mut invalid = before.clone();
            invalid[field] = value;
            assert!(
                Sdk.normalize(&context, "tool.before", &invalid).is_err(),
                "{field}"
            );
        }
        assert!(Sdk.normalize(&context, "tool.after", &before).is_err());
        let mut after = before.clone();
        after["result"] = json!({"text":"done"});
        after["event"] = json!("tool.after");
        assert_eq!(
            Sdk.normalize(&context, "tool.after", &after).unwrap()["tool"]["result"],
            json!({"text":"done"})
        );
    }
    #[test]
    fn semantic_profile_accepts_rewrite_and_withholding_and_rejects_unverified_effects() {
        let document = json!({"spec":{"agents":{"app":{"adapter":"sdk"}},
            "execution":{"default_event_budget_ms":1000}}});
        let mut capabilities =
            crate::adapter::catalog::SDK.capabilities("aw-hook-source/v1", "application");
        assert!(crate::reload::scope_policy(&document, "app", &[], &capabilities).is_ok());
        capabilities
            .failure_actions
            .insert("tool.after".into(), vec!["withhold_result".into()]);
        assert!(crate::reload::scope_policy(&document, "app", &[], &capabilities).is_ok());
        capabilities.failure_actions.clear();

        // Backward compatibility: observe/block-only capabilities remain valid.
        let mut legacy = capabilities.clone();
        legacy
            .events
            .insert("tool.before".into(), vec!["observe".into(), "block".into()]);
        legacy
            .events
            .insert("tool.after".into(), vec!["observe".into()]);
        assert!(crate::reload::scope_policy(&document, "app", &[], &legacy).is_ok());

        capabilities
            .events
            .get_mut("tool.after")
            .unwrap()
            .push("block".into());
        assert!(crate::reload::scope_policy(&document, "app", &[], &capabilities).is_err());
        capabilities.events.get_mut("tool.after").unwrap().pop();
        capabilities
            .events
            .get_mut("tool.before")
            .unwrap()
            .push("ask".into());
        assert!(validate_capabilities(&capabilities).is_ok());
        capabilities.events.get_mut("tool.before").unwrap().pop();
        capabilities.version = "v0".into();
        assert!(crate::reload::scope_policy(&document, "app", &[], &capabilities).is_err());
        capabilities.version = "aw-hook-source/v1".into();
        capabilities
            .failure_actions
            .insert("tool.before".into(), vec!["withhold_result".into()]);
        assert!(crate::reload::scope_policy(&document, "app", &[], &capabilities).is_err());
        capabilities.failure_actions.clear();
        capabilities
            .failure_actions
            .insert("tool.after".into(), vec!["block".into()]);
        assert!(crate::reload::scope_policy(&document, "app", &[], &capabilities).is_err());
    }

    #[test]
    fn model_senders_share_metadata_but_cannot_supply_binding_identity() {
        let binding = NativeContext {
            target: "app".into(),
            instance_id: "owned".into(),
            cwd: "/tmp".into(),
        };
        let event = "model.before_request";
        let native = json!({"event":event, "session_id":"session", "turn_id":"turn",
            "model_request":{"request_id":"request", "attempt":1, "api":"chat-completions",
                "model":"chosen", "body_sha256":"a".repeat(64)}});
        let output = model_request(&binding, "pi", &native).unwrap();
        assert_eq!(
            output["agent"],
            json!({"adapter":"pi","binding_id":"app","instance_id":"owned"})
        );
        assert_eq!(output["native"], json!({}));
        assert_eq!(output["model_request"], native["model_request"]);
        assert_eq!(output["turn_id"], "turn");
        assert!(Sdk.normalize(&binding, event, &native).is_err());

        let mut sdk = native.clone();
        sdk["api_version"] = json!(SDK_PROTOCOL);
        assert!(model_request(&binding, "pi", &sdk).is_err());
        let mut expected = Sdk.normalize(&binding, event, &sdk).unwrap();
        expected["agent"]["adapter"] = json!("pi");
        assert_eq!(output, expected);

        for (field, value) in [
            ("event", json!("session.start")),
            ("agent", json!({"instance_id":"other"})),
            ("body", json!("private")),
            ("session_id", json!(" ")),
        ] {
            let mut invalid = native.clone();
            invalid[field] = value;
            assert!(model_request(&binding, "pi", &invalid).is_err(), "{field}");
        }
    }
}
