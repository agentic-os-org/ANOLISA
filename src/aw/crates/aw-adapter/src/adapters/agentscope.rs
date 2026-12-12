//! AgentScope public factory bridge with explicit application opt-in.

use crate::{
    adapter::{
        self, Adapter, HookEvent, HookOutput, LaunchContext, LaunchInput, LaunchPlan,
        NativeContext, PreparedLaunch, Readiness,
    },
    Exit, Result,
};
use aw_core::admission::{AdapterCapabilities as Capabilities, AdmittedStep};
use serde_json::{json, Value};
use std::{collections::BTreeMap, fs, time::Duration};

pub(crate) struct AgentScope;
struct Prepared {
    input: LaunchInput,
    version: String,
}

/// The bridge withholds an unchecked final result only when `ToolResponse`
/// replacement already works; older SDKs cannot express the withheld reply.
fn withholding_supported(version: &str) -> bool {
    // Leading dotted numeric segments order releases; a suffix such as
    // 2.0.6.post1 parses to a zero extra segment and stays supported.
    fn segments(value: &str) -> Vec<u64> {
        value
            .split('.')
            .map(|part| part.parse::<u64>().unwrap_or(0))
            .collect()
    }
    let supported = segments("2.0.6");
    let provided = segments(version);
    for (index, segment) in provided.iter().enumerate() {
        let floor = supported.get(index).copied().unwrap_or(0);
        if *segment != floor {
            return *segment > floor;
        }
    }
    // Short metadata ("2", "2.0") is missing segments; missing segments are
    // zero and must still clear every remaining floor segment. Extra segments
    // ("2.0.6.post1") compare as zero against an implicit zero floor.
    provided.len() >= supported.len() || supported[provided.len()..].iter().all(|floor| *floor == 0)
}

impl Adapter for AgentScope {
    fn prepare(
        &self,
        input: LaunchInput,
        cancelled: &std::sync::atomic::AtomicBool,
    ) -> Result<Box<dyn PreparedLaunch>> {
        if !input.options.is_empty() {
            return Err("AgentScope uses an explicit public factory Bridge; native override flags are unsupported".into());
        }
        let first = input
            .command
            .args
            .first()
            .and_then(|arg| arg.to_str())
            .ok_or("AgentScope requires a Python script or -m module entrypoint")?;
        if first == "-m" {
            if !input
                .command
                .args
                .get(1)
                .and_then(|arg| arg.to_str())
                .is_some_and(|arg| !arg.is_empty() && !arg.starts_with('-'))
            {
                return Err("AgentScope -m requires a module name".into());
            }
        } else if first.starts_with('-') || !first.ends_with(".py") {
            return Err("AgentScope requires a Python script or -m module entrypoint; interpreter override flags are unsupported".into());
        }
        let script = r#"import sys
from importlib.metadata import version
from pathlib import Path
Path(sys.argv[1]).write_text(version('agentscope'), encoding='utf-8')
"#;
        let probe = adapter::Probe(cancelled).python_output(
            &input.command,
            &["-c".into(), script.into()],
            adapter::PYTHON_PROBE_TIMEOUT,
        )?;
        let version = crate::version::reported(&probe, "AgentScope")?;
        Ok(Box::new(Prepared { input, version }))
    }
    fn normalize(&self, binding: &NativeContext, event: &str, native: &Value) -> Result<Value> {
        normalize(binding, event, native)
    }
    fn reply(&self, blocked: bool) -> HookOutput {
        HookOutput {
            exit: Exit::Code(if blocked { 2 } else { 0 }),
            stdout: Vec::new(),
            stderr: if blocked {
                b"Request blocked by AW policy\n".to_vec()
            } else {
                Vec::new()
            },
        }
    }
}
impl PreparedLaunch for Prepared {
    fn capabilities(&self) -> Capabilities {
        let mut capabilities =
            super::super::adapter::catalog::AGENTSCOPE.capabilities(&self.version, "factory");
        if self.version != "2.0.6" {
            capabilities.events.remove("compact.before");
            capabilities.events.remove("model.before_request");
        }
        if withholding_supported(&self.version) {
            capabilities
                .failure_actions
                .insert("tool.after".into(), vec!["withhold_result".into()]);
        }
        capabilities
    }
    fn validate_steps(&self, steps: &[AdmittedStep]) -> Result<()> {
        event_routes(&self.input.document, steps).map(|_| ())
    }
    fn configure(&mut self, context: &LaunchContext<'_>) -> Result<LaunchPlan> {
        let (events, hooks) = event_routes(&self.input.document, context.steps)?;
        let token = fs::read_to_string("/proc/sys/kernel/random/uuid")?
            .trim()
            .to_owned();
        let ready = context.files.directory().join("agentscope-ready.json");
        // Providers spawned by the task scope inherit this environment; the
        // bridge process itself runs with bridge import paths appended, which
        // must not leak into Provider processes.
        // JSON carries text; non-UTF-8 environment bytes cannot survive the
        // round trip, so reject them instead of corrupting Provider context.
        let mut provider_environment = BTreeMap::new();
        for (key, value) in &self.input.command.environment {
            let key = key
                .to_str()
                .ok_or("Provider environment keys must be valid UTF-8")?;
            let value = value
                .to_str()
                .ok_or("Provider environment values must be valid UTF-8")?;
            provider_environment.insert(key.to_owned(), value.to_owned());
        }
        let native = context.files.write(
            "agentscope-hooks.json",
            &serde_json::to_vec(&json!({
                "executable": context.executable, "binding": context.binding_path,
                "ready_path": ready, "ready_token": token, "hooks": hooks,
                "provider_environment": provider_environment,
                "resident_policy_reload": true,
            }))?,
        )?;
        context.files.write(
            "aw_skill.py",
            include_bytes!("../../native/qwenpaw/aw_skill.py"),
        )?;
        context.files.write(
            "aw_agentscope.py",
            include_bytes!("../../native/agentscope/aw_agentscope.py"),
        )?;
        context.files.write(
            "aw_scope_ledger.py",
            include_bytes!("../../native/agentscope/aw_scope_ledger.py"),
        )?;
        context.files.write(
            "aw_private.py",
            include_bytes!("../../native/qwenpaw/aw_private.py"),
        )?;
        context.files.write(
            "aw_execution.py",
            include_bytes!("../../native/agentscope/aw_execution.py"),
        )?;
        context.files.write(
            "aw_submission.py",
            include_bytes!("../../native/agentscope/aw_submission.py"),
        )?;
        context.files.write(
            "aw_model.py",
            include_bytes!("../../native/agentscope/aw_model.py"),
        )?;
        let mut command = self.input.command.clone();
        let inherited = command.environment.get(std::ffi::OsStr::new("PYTHONPATH"));
        let mut paths = vec![context.files.directory().to_path_buf()];
        if let Some(inherited) = inherited {
            paths.extend(std::env::split_paths(inherited));
        }
        command
            .environment
            .insert("PYTHONPATH".into(), std::env::join_paths(paths)?);
        command
            .environment
            .insert("PYTHONDONTWRITEBYTECODE".into(), "1".into());
        command
            .environment
            .insert("AW_NATIVE_CONFIG".into(), native.into_os_string());
        // Providers retain the original launch environment, without bridge import paths.
        let provider_environment = self.input.command.environment.clone();
        Ok(LaunchPlan {
            command,
            provider_environment,
            events,
            readiness: Some(Readiness {
                path: ready,
                token,
                adapter: "agentscope".into(),
                hooks: hooks.len(),
                timeout: Duration::from_secs(30),
            }),
        })
    }
}

pub(crate) const fn route_options(_: &str) -> aw_core::routes::RouteOptions<'static> {
    // After wrappers are outermost, so they also observe an inner before denial.
    aw_core::routes::RouteOptions {
        events: &[
            "session.start",
            "input.submit",
            "model.before_request",
            "tool.after",
            "tool.before",
            "turn.stop",
            "compact.before",
        ],
        observe_events: &[],
        event_filter: aw_core::routes::EventFilter::All,
        max_budget_ms: aw_core::routes::DEFAULT_MAX_BUDGET_MS,
        reverse_on_result_replacement: true,
        include_replace_result: true,
        include_replace_input: false,
        include_tool_selectors: false,
        skill_check: aw_core::routes::SkillCheck::Tool {
            source_id: "agentscope",
            tool_name: "Skill",
        },
    }
}

pub(crate) fn event_routes(
    document: &Value,
    steps: &[AdmittedStep],
) -> Result<(BTreeMap<String, HookEvent>, Vec<Value>)> {
    let prepared = aw_core::routes::compile(document, steps, &route_options("agentscope"))
        .map_err(|error| {
            super::sdk_tools::format_route_error(
                error,
                "invalid native event budget",
                "AgentScope native event budgets must be 1..55000 ms",
                "AgentScope native event budgets must be integer milliseconds in 1..55000 ms",
            )
        })?;
    Ok(super::sdk_tools::convert_routes(&prepared))
}

pub(super) fn approval_factory(caps: &Capabilities) -> bool {
    caps.adapter == "agentscope" && caps.version == crate::deployment::AGENTSCOPE_APPROVAL_VERSION
}

pub(super) fn validate_sdk(caps: &Capabilities) -> Result<()> {
    if caps.events.contains_key("model.before_request") && caps.version != "2.0.6" {
        return Err("AgentScope model checks require the 2.0.6 factory".into());
    }
    if approval_factory(caps) {
        let ceiling = crate::deployment::agentscope_approvals().capabilities;
        if caps.post_permission
            || !caps.failure_actions.is_empty()
            || caps.events.iter().any(|(event, effects)| {
                ceiling
                    .events
                    .get(event)
                    .is_none_or(|allowed| effects.iter().any(|effect| !allowed.contains(effect)))
            })
        {
            return Err("unsupported AgentScope approval profile".into());
        }
    } else if caps.events.contains_key("permission.request")
        || caps.events.values().flatten().any(|effect| effect == "ask")
    {
        return Err("AgentScope approval presenter profile required".into());
    }
    Ok(())
}

fn identifier<'a>(value: &'a Value, label: &str) -> Result<&'a str> {
    value
        .as_str()
        .filter(|value| !value.trim().is_empty() && value.len() <= 512)
        .ok_or_else(|| format!("AgentScope requires nonempty {label} (up to 512 bytes)").into())
}

fn normalize(binding: &NativeContext, event: &str, native: &Value) -> Result<Value> {
    if native["event"] == event
        && (matches!(event, "turn.stop" | "compact.before")
            || (event == "session.start" && native["seam"] == "on_reply"))
    {
        return super::lifecycle::normalize(binding, "agentscope", event, native);
    }
    if event == "model.before_request" {
        return super::sdk::model_request(binding, "agentscope", native);
    }
    if event == "input.submit" && native["event"] == event {
        return super::submission::normalize(binding, native, "agentscope", "input_text");
    }
    if !matches!(event, "tool.before" | "tool.after" | "permission.request")
        || native["event"] != event
    {
        return Err("AgentScope callback event does not match the binding".into());
    }
    let session = identifier(&native["session_id"], "session_id")?;
    identifier(&native["tool_call"]["id"], "tool_call.id")?;
    let call = identifier(&native["invocation_id"], "invocation_id")?;
    let tool = identifier(&native["tool_call"]["name"], "tool_call.name")?;
    native["tool_call"]["input"]
        .as_str()
        .ok_or("AgentScope tool_call.input must be a string")?;
    let input = native
        .get("effective_input")
        .filter(|input| input.is_object())
        .ok_or("AgentScope requires SDK-effective input arguments")?;
    if event == "tool.after" && !native["tool_response"].is_object() {
        return Err("AgentScope tool.after requires a native tool_response object".into());
    }
    let mut normalized = json!({
        "name": event,
        "agent": {"adapter": "agentscope", "binding_id": binding.target, "instance_id": binding.instance_id},
        "session_id": session,
        "tool": {"name": tool, "native_name": tool, "call_id": call, "input": input,
            "result": native.get("tool_response").cloned().unwrap_or(Value::Null)},
        "native": native,
    });
    if event == "permission.request" || native.get("raw_input_json").is_some() {
        let raw = native["raw_input_json"]
            .as_str()
            .ok_or("missing approval arguments")?;
        let cwd = native.get("cwd").ok_or("missing tool working directory")?;
        if (!cwd.is_null()
            && !cwd
                .as_str()
                .is_some_and(|s| std::path::Path::new(s).is_absolute()))
            || native["tool_call"]["input"] != raw
            || !crate::input::approval_input_matches(raw, input)
        {
            return Err("invalid AgentScope approval snapshot".into());
        }
        normalized["tool"]["raw_input_json"] = json!(raw);
        normalized["tool"]["cwd"] = cwd.clone();
    }
    Ok(normalized)
}

#[cfg(test)]
mod tests {
    use super::*;
    use aw_core::admission::StepExecution;
    use std::path::PathBuf;

    #[test]
    fn single_use_approvals_bind_the_pinned_factory_and_native_call() {
        let mut caps = crate::deployment::agentscope_approvals().capabilities;
        assert!(validate_sdk(&caps).is_ok());
        assert!(!caps.post_permission);
        caps.version = "2.0.6".into();
        assert!(validate_sdk(&caps).is_err());
        let default = adapter::catalog::AGENTSCOPE.capabilities("2.0.6", "factory");
        assert!(validate_sdk(&default).is_ok());
        assert!(!default.events.contains_key("permission.request"));

        let raw = r#"{"n":9007199254740993,"f":1000.5}"#;
        let mut payload = json!({"event":"permission.request", "session_id":"session",
            "invocation_id":"invocation", "tool_call":{"id":"native-id", "name":"local", "input":raw},
            "effective_input":serde_json::from_str::<Value>(raw).unwrap(), "raw_input_json":raw, "cwd":null});
        let tool = normalize(&binding(), "permission.request", &payload).unwrap()["tool"].clone();
        assert_eq!(tool["raw_input_json"], raw);
        assert_eq!(tool["call_id"], "invocation");
        assert_eq!(tool.get("cwd"), Some(&Value::Null));
        payload["cwd"] = json!("relative");
        assert!(normalize(&binding(), "permission.request", &payload).is_err());
        payload.as_object_mut().unwrap().remove("cwd");
        assert!(normalize(&binding(), "permission.request", &payload).is_err());
    }

    #[test]
    fn session_start_uses_first_native_reply_identity() {
        let native = json!({"event":"session.start","seam":"on_reply","session_id":"native"});
        let event = normalize(&binding(), "session.start", &native).unwrap();
        assert_eq!(event["session_id"], "native");
        assert!(event.get("turn_id").is_none());
        assert!(normalize(
            &binding(),
            "session.start",
            &json!({"event":"session.start","session_id":"native"})
        )
        .is_err());
        assert!(normalize(&binding(), "session.end", &native).is_err());
    }

    #[test]
    fn compact_keeps_attempt_identity_without_history() {
        let native = json!({"event":"compact.before","session_id":"session",
            "compaction":{"id":"attempt","trigger":"unknown"}});
        let event = normalize(&binding(), "compact.before", &native).unwrap();
        assert_eq!(event["compaction"], native["compaction"]);
        assert_eq!(event["native"], json!({}));
        assert!(event.get("turn_id").is_none());
        assert!(normalize(&binding(), "turn.stop", &native).is_err());
        let mut selected = native;
        selected["compaction_context"] = json!({"scope":"selected","messages":[{"role":"user"}]});
        let event = normalize(&binding(), "compact.before", &selected).unwrap();
        assert_eq!(event["compaction_context"], selected["compaction_context"]);
        assert_eq!(event["native"], json!({}));
    }

    #[test]
    fn turn_stop_retains_native_reply_identity_and_reason() {
        let binding = NativeContext {
            target: "agentscope".into(),
            instance_id: "instance".into(),
            cwd: "/work".into(),
        };
        let native = json!({"event":"turn.stop","session_id":"session","turn_id":"reply","reason":"interrupted"});
        let normalized = normalize(&binding, "turn.stop", &native).unwrap();
        assert_eq!(normalized["turn_id"], "reply");
        assert_eq!(normalized["native"]["reason"], "interrupted");
        assert!(normalized.get("tool").is_none());
    }

    #[test]
    fn factory_checks_only_model_metadata_on_supported_versions() {
        let mut caps = adapter::catalog::AGENTSCOPE.capabilities("2.0.6", "factory");
        assert_eq!(caps.events["model.before_request"], ["observe", "block"]);
        assert!(validate_sdk(&caps).is_ok());
        caps.version = "2.0.5".into();
        assert!(validate_sdk(&caps).is_err());
        let native = json!({"event":"model.before_request","session_id":"native","turn_id":"turn",
            "model_request":{"api":"chat-completions","model":"primary","request_id":"call",
                             "attempt":2,"body_sha256":"a".repeat(64)}});
        let event = normalize(&binding(), "model.before_request", &native).unwrap();
        assert_eq!(event["model_request"], native["model_request"]);
        assert_eq!(event["agent"]["adapter"], "agentscope");
        assert_eq!(event["turn_id"], "turn");
        assert_eq!(event["native"], json!({}));
        assert!(event.get("tool").is_none());
        let mut leaked = native;
        leaked["messages"] = json!([]);
        assert!(normalize(&binding(), "model.before_request", &leaked).is_err());
    }

    #[test]
    fn withholding_requires_a_bridge_capable_sdk_version() {
        assert!(withholding_supported("2.0.6"));
        assert!(withholding_supported("2.0.6.0"));
        assert!(withholding_supported("2.0.6.post1"));
        assert!(withholding_supported("2.0.10"));
        assert!(withholding_supported("3.0.0"));
        assert!(!withholding_supported("2.0.5"));
        assert!(!withholding_supported("1.9.9"));
        assert!(!withholding_supported("2"));
        assert!(!withholding_supported("2.0"));
    }

    #[test]
    fn skill_routes_select_only_the_admitted_native_operation() {
        let mut step = AdmittedStep {
            assurance: None,
            post_permission: false,
            event: "tool.before".into(),
            step_id: "skill".into(),
            provider: "security".into(),
            event_tools: vec!["*".into()],
            step_tools: vec!["native:agentscope:Skill".into()],
            on_error: "block".into(),
            execution: StepExecution::Provider {
                operation: "check_skill".into(),
                effects: vec!["observe".into(), "block".into()],
            },
        };
        let document = json!({"spec":{"events":{},"execution":{"default_event_budget_ms":5000}}});
        assert_eq!(
            event_routes(&document, &[step.clone()]).unwrap().1[0]["skill_check"],
            true
        );
        step.step_tools = vec!["native:qwenpaw:Skill".into()];
        assert!(event_routes(&document, &[step]).unwrap().1[0]
            .get("skill_check")
            .is_none());
    }

    #[test]
    fn replacement_registers_outermost_so_observers_unwind_first() {
        let steps: Vec<_> = ["observe", "user", "compress"]
            .into_iter()
            .map(|id| AdmittedStep {
                assurance: None,
                post_permission: false,
                event: "tool.after".into(),
                step_id: id.into(),
                provider: id.into(),
                event_tools: vec!["*".into()],
                step_tools: vec!["*".into()],
                on_error: "report".into(),
                execution: if id == "user" {
                    StepExecution::Native
                } else {
                    StepExecution::Provider {
                        operation: "record".into(),
                        effects: vec![if id == "compress" {
                            "replace_result"
                        } else {
                            "observe"
                        }
                        .into()],
                    }
                },
            })
            .collect();
        let (events, hooks) = event_routes(
            &json!({"spec":{"events":{},"execution":{"default_event_budget_ms":5000}}}),
            &steps,
        )
        .unwrap();
        assert_eq!(
            hooks
                .iter()
                .map(|hook| hook["step"].as_str().unwrap())
                .collect::<Vec<_>>(),
            ["compress", "user", "observe"]
        );
        assert_eq!(
            events["tool.after"].replacement_step.as_deref(),
            Some("compress")
        );
        assert_eq!(hooks[0]["replace_result"], true);
        assert_eq!(hooks[1]["replace_result"], false);
        assert_eq!(hooks[2]["replace_result"], false);
    }

    fn binding() -> NativeContext {
        NativeContext {
            instance_id: "instance".into(),
            target: "sdk".into(),
            cwd: PathBuf::from("/cwd"),
        }
    }

    #[test]
    fn submission_routes_preserve_text_identity_and_step_order() {
        let native = json!({"event":"input.submit", "session_id":"session",
            "aw_turn_id":"turn", "input_text":"first\nsecond"});
        let event = normalize(&binding(), "input.submit", &native).unwrap();
        assert_eq!(event["input"]["text"], "first\nsecond");
        assert_eq!(event["turn_id"], "turn");
        assert!(event.get("tool").is_none());
        for field in ["session_id", "aw_turn_id", "input_text"] {
            let mut invalid = native.clone();
            invalid[field] = Value::Null;
            assert!(normalize(&binding(), "input.submit", &invalid).is_err());
        }
        let steps: Vec<_> = ["prompt", "pii"]
            .into_iter()
            .map(|id| AdmittedStep {
                assurance: None,
                post_permission: false,
                event: "input.submit".into(),
                step_id: id.into(),
                provider: "security".into(),
                event_tools: vec!["*".into()],
                step_tools: vec!["*".into()],
                on_error: "block".into(),
                execution: StepExecution::Provider {
                    operation: id.into(),
                    effects: vec!["observe".into(), "block".into()],
                },
            })
            .collect();
        let (events, hooks) = event_routes(
            &json!({"spec":{"events":{},"execution":{"default_event_budget_ms":5000}}}),
            &steps,
        )
        .unwrap();
        assert_eq!(events["input.submit"].steps.len(), 2);
        assert_eq!(hooks[0]["step"], "prompt");
        assert_eq!(hooks[1]["step"], "pii");
        assert!(normalize(&binding(), "tool.before", &native).is_err());
    }

    #[test]
    fn normalization_keeps_native_terminal_and_call_identity() {
        let native = json!({"event": "tool.after", "session_id": "session-one", "invocation_id": "invocation-one", "effective_input": {"nested":[true,null]}, "tool_call": {
            "id": "same-call", "name": "any-tool", "input": "{\"nested\":[true,null]"},
            "tool_response": {"state": "interrupted", "content": []}});
        let value = normalize(&binding(), "tool.after", &native).unwrap();
        assert_eq!(value["agent"]["adapter"], "agentscope");
        assert_eq!(value["tool"]["input"], json!({"nested": [true, null]}));
        assert_eq!(value["tool"]["call_id"], "invocation-one");
        assert_eq!(value["tool"]["result"], native["tool_response"]);
        assert_eq!(value["native"], native);
    }

    #[test]
    fn incomplete_or_mismatched_native_callbacks_are_rejected() {
        let mut native = json!({"event": "tool.before", "session_id": "session", "invocation_id": "invocation", "effective_input": {}, "tool_call": {
            "id": "call", "name": "tool", "input": "{}"}});
        assert!(normalize(&binding(), "tool.after", &native).is_err());
        native["event"] = json!("tool.after");
        assert!(normalize(&binding(), "tool.after", &native).is_err());
        native["tool_response"] = json!({});
        native["session_id"] = json!("");
        assert!(normalize(&binding(), "tool.after", &native).is_err());
        native["session_id"] = json!("session");
        native["tool_call"]["input"] = Value::Null;
        assert!(normalize(&binding(), "tool.after", &native).is_err());
        native["tool_call"]["input"] = json!("{}");
        assert!(normalize(&binding(), "tool.after", &native).is_ok());
        native["effective_input"] = Value::Null;
        assert!(normalize(&binding(), "tool.after", &native).is_err());
        native["effective_input"] = json!([]);
        assert!(normalize(&binding(), "tool.after", &native).is_err());
        native["effective_input"] = json!({});
        native["invocation_id"] = Value::Null;
        assert!(normalize(&binding(), "tool.after", &native).is_err());
    }
}
