use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use cosh_platform::audit::{evaluate, LoadedPolicy, PolicySource};
use cosh_types::audit::{Action, ActionSubsystem, Decision, Outcome};
use tokio::sync::Mutex;

use crate::headless::public::stream::{Event as PublicEvent, Progress};
use crate::provider::{ProviderRetry, RetryNotifier};

use super::{tool_execution::IN_BAND_MARKER, CoshCore};
use crate::provider::IncompleteReason;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum PublicTerminalReason {
    ApprovalRequired,
    UserInputRequired,
    MaxToolCalls,
    CleanupFailed,
    Incomplete(IncompleteReason),
    Other(&'static str),
}

impl PublicTerminalReason {
    pub(super) fn code(self) -> &'static str {
        match self {
            Self::ApprovalRequired => "approval_required",
            Self::UserInputRequired => "user_input_required",
            Self::MaxToolCalls => "max_tool_calls",
            Self::CleanupFailed => "cleanup_failed",
            Self::Incomplete(reason) => reason.code(),
            Self::Other(code) => code,
        }
    }

    pub(super) fn from_shared_code(code: &'static str) -> Self {
        match code {
            "approval_required" => Self::ApprovalRequired,
            "user_input_required" => Self::UserInputRequired,
            "max_tool_calls" => Self::MaxToolCalls,
            "cleanup_failed" => Self::CleanupFailed,
            other => Self::Other(other),
        }
    }
}

pub(crate) struct PublicHeadlessRuntime {
    pub(super) tool_calls: u32,
    pub(super) max_tool_calls: u32,
    pub(super) terminal: Option<PublicTerminalReason>,
    pub(super) cleanup_failure: Arc<AtomicBool>,
    pub(super) mcp_enabled: bool,
    pub(super) retain_command_output: bool,
    /// Shared with the provider retry hook, which reports a wait from inside
    /// `generate` while this runtime is not on the stack.
    pub(super) progress: Option<Arc<Mutex<Progress>>>,
    skill_context: String,
    policies: Vec<LoadedPolicy>,
}

impl PublicHeadlessRuntime {
    pub(crate) fn new(policies: Vec<LoadedPolicy>, max_tool_calls: Option<u32>) -> Self {
        Self {
            tool_calls: 0,
            max_tool_calls: max_tool_calls.unwrap_or(30),
            terminal: None,
            cleanup_failure: Arc::new(AtomicBool::new(false)),
            mcp_enabled: false,
            retain_command_output: false,
            progress: None,
            skill_context: String::new(),
            policies,
        }
    }

    pub(super) fn terminal_code(&self) -> Option<&'static str> {
        self.terminal
            .map(PublicTerminalReason::code)
            .or_else(|| self.progress_failure())
    }

    /// Code of a progress record that could not be written. Covers the retry
    /// hook, which writes without access to `terminal`.
    ///
    /// `try_lock` is sufficient by timing: this is read once the provider call
    /// has returned, so the retry hook (the only writer of `failure`) is no
    /// longer on the stack, and the runtime's own emit paths hold the lock only
    /// across a single record write and report their result through `terminal`
    /// instead. A contested lock therefore means a write in progress whose
    /// outcome is recorded by that path, not a lost failure code.
    fn progress_failure(&self) -> Option<&'static str> {
        self.progress
            .as_ref()
            .and_then(|progress| progress.try_lock().ok())
            .and_then(|progress| progress.failure())
    }

    pub(super) fn cleanup_failed(&self) -> bool {
        self.cleanup_failure.load(Ordering::SeqCst)
    }

    pub(crate) fn enable_mcp(&mut self) {
        self.mcp_enabled = true;
    }

    pub(crate) fn enable_command_output_retention(&mut self) {
        self.retain_command_output = true;
    }

    pub(crate) fn with_progress(mut self, progress: Progress) -> Self {
        self.progress = Some(Arc::new(Mutex::new(progress)));
        self
    }

    /// Hook reporting each provider retry wait as a `provider_retry` record,
    /// present only when the public JSONL stream is enabled.
    pub(super) fn retry_notifier(public: &Self) -> Option<RetryNotifier> {
        let progress = Arc::clone(public.progress.as_ref()?);
        Some(RetryNotifier::new(move |retry: ProviderRetry| {
            let progress = Arc::clone(&progress);
            Box::pin(async move {
                let mut progress = progress.lock().await;
                let event = PublicEvent::ProviderRetry {
                    attempt: retry.attempt,
                    delay_ms: retry.delay.as_millis() as u64,
                };
                // A failed write is kept on the sink and becomes the task's
                // failure code through `terminal_code`.
                let _ = progress.emit(event).await;
            })
        }))
    }

    pub(crate) fn with_skill_context(mut self, context: String) -> Self {
        self.skill_context = context;
        self
    }

    pub(super) fn append_skill_context(&self, prompt: &mut String) {
        prompt.push_str(&self.skill_context);
    }

    pub(crate) fn cleanup_status(&self) -> Arc<AtomicBool> {
        Arc::clone(&self.cleanup_failure)
    }

    pub(super) fn outcome(decisions: &[Decision]) -> Outcome {
        decisions
            .iter()
            .map(|decision| decision.outcome)
            .fold(Outcome::Allow, narrow_outcome)
    }

    pub(crate) fn allows_task_result_read(&self) -> bool {
        Self::outcome(&self.decisions(
            crate::compaction::READ_TOOL_RESULT,
            &serde_json::Value::Null,
        )) == Outcome::Allow
    }

    pub(super) fn decisions(&self, tool_name: &str, params: &serde_json::Value) -> Vec<Decision> {
        let mut actions = vec![public_policy_action(tool_name, params)];
        if tool_name == "run_command" {
            if let (Some(program), Ok(args)) = (
                params.get("program").and_then(serde_json::Value::as_str),
                serde_json::from_value::<Vec<String>>(
                    params
                        .get("args")
                        .cloned()
                        .unwrap_or_else(|| serde_json::json!([])),
                ),
            ) {
                actions.push(cosh_platform::audit::action::shell_action_from_argv(
                    program, &args,
                ));
                if let Some(name) = std::path::Path::new(program)
                    .file_name()
                    .and_then(|name| name.to_str())
                    .filter(|name| *name != program)
                {
                    actions.push(cosh_platform::audit::action::shell_action_from_argv(
                        name, &args,
                    ));
                }
            }
        }
        self.policies
            .iter()
            .filter(|policy| matches!(policy.source, PolicySource::UserFile(_)))
            .flat_map(|policy| actions.iter().map(move |action| evaluate(action, policy)))
            .collect()
    }
}

impl CoshCore {
    pub(super) async fn retain_mcp_result(
        &mut self,
        result: crate::tool::ToolResult,
    ) -> crate::tool::ToolResult {
        use std::fmt::Write as _;

        let output = result.output;
        let sanitized =
            tokio::task::spawn_blocking(move || crate::redaction::redact_log_stream(&output)).await;
        let Ok(text) = sanitized else {
            return crate::tool::ToolResult::error(
                "MCP output could not be sanitized for preview and retention",
            );
        };
        let bytes = text.len();
        let (mut output, _) = self.truncator.truncate(&text);
        match self.compaction.retain_filtered_task_result(text).await {
            Ok(id) => {
                let _ = write!(output, "\n[Retained MCP output: {bytes} readable bytes. Use read_tool_result with result_id: {id} and tail=true for the end.]");
                self.compaction
                    .record_retained_tool_result(self.messages.len(), id);
            }
            Err(reason) => {
                let _ = write!(output, "\n[MCP output not retained: {reason}]");
            }
        }
        crate::tool::ToolResult { output, ..result }
    }

    pub(crate) fn public_progress_writable(&self) -> bool {
        self.public
            .as_ref()
            .and_then(|public| public.progress.as_ref())
            .is_none_or(|progress| progress.try_lock().is_ok_and(|guard| guard.writable()))
    }

    pub(super) async fn emit_public_text(
        &mut self,
        text: &str,
        emitted: &mut usize,
        complete: bool,
        may_be_question: bool,
    ) -> Result<(), &'static str> {
        let Some(public) = &mut self.public else {
            return Ok(());
        };
        let Some(progress) = &public.progress else {
            return Ok(());
        };
        let mut progress = progress.lock().await;
        let pending = &text[*emitted..];
        let end = if may_be_question {
            pending.find(IN_BAND_MARKER).unwrap_or_else(|| {
                if complete {
                    return pending.len();
                }
                // A provider can split an in-band control marker over several deltas.
                let suffix = (1..IN_BAND_MARKER.len())
                    .rev()
                    .find(|&len| pending.ends_with(&IN_BAND_MARKER[..len]))
                    .unwrap_or(0);
                pending.len() - suffix
            })
        } else {
            pending.len()
        };
        let result = progress.text(&pending[..end]).await;
        *emitted += end;
        drop(progress);
        Self::record_public_output_error(public, result)
    }

    pub(super) async fn emit_public_tool(
        &mut self,
        name: &str,
        is_error: Option<bool>,
    ) -> Result<(), &'static str> {
        let Some(public) = &mut self.public else {
            return Ok(());
        };
        let Some(progress) = &public.progress else {
            return Ok(());
        };
        let (name, mcp_server) = match self.tools.get(name) {
            Some(tool) => (tool.name(), tool.mcp_server_name()),
            None if name == crate::compaction::READ_TOOL_RESULT
                && self.compaction.task_results_enabled() =>
            {
                (name, None)
            }
            None => return Ok(()),
        };
        let call_id = public.tool_calls;
        let event = match is_error {
            Some(is_error) => PublicEvent::ToolFinished {
                call_id,
                name,
                mcp_server,
                is_error,
            },
            None => PublicEvent::ToolStarted {
                call_id,
                name,
                mcp_server,
            },
        };
        let result = progress.lock().await.emit(event).await;
        Self::record_public_output_error(public, result)
    }

    fn record_public_output_error(
        public: &mut PublicHeadlessRuntime,
        result: Result<(), &'static str>,
    ) -> Result<(), &'static str> {
        result.inspect_err(|&code| {
            public.terminal = Some(PublicTerminalReason::Other(code));
        })
    }
}

fn public_policy_action(tool_name: &str, params: &serde_json::Value) -> Action {
    let params = if tool_name == crate::compaction::READ_TOOL_RESULT {
        &serde_json::Value::Null
    } else {
        params
    };
    let target_key = if tool_name == "run_command" {
        "program"
    } else {
        "path"
    };
    let target = params
        .get(target_key)
        .and_then(serde_json::Value::as_str)
        .map(str::to_string);
    let mut args = Vec::new();
    if let Some(object) = params.as_object() {
        for (key, value) in object {
            if key != target_key {
                append_policy_args(&mut args, key, value);
            }
        }
    }
    Action {
        subsystem: ActionSubsystem::Cosh,
        operation: tool_name.to_string(),
        target,
        args,
        raw: None,
    }
}

fn append_policy_args(args: &mut Vec<(String, String)>, key: &str, value: &serde_json::Value) {
    if let serde_json::Value::Array(values) = value {
        for value in values {
            append_policy_args(args, key, value);
        }
        return;
    }
    let value = value
        .as_str()
        .map(str::to_string)
        .unwrap_or_else(|| value.to_string());
    args.push((key.to_string(), value));
}

pub(super) fn narrow_outcome(current: Outcome, candidate: Outcome) -> Outcome {
    match (current, candidate) {
        (Outcome::Deny, _) | (_, Outcome::Deny) => Outcome::Deny,
        (Outcome::RequireApproval, _) | (_, Outcome::RequireApproval) => Outcome::RequireApproval,
        _ => Outcome::Allow,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn terminal_reasons_keep_stable_public_codes() {
        assert_eq!(
            PublicTerminalReason::ApprovalRequired.code(),
            "approval_required"
        );
        assert_eq!(
            PublicTerminalReason::UserInputRequired.code(),
            "user_input_required"
        );
        assert_eq!(PublicTerminalReason::MaxToolCalls.code(), "max_tool_calls");
        assert_eq!(PublicTerminalReason::CleanupFailed.code(), "cleanup_failed");
        assert_eq!(
            PublicTerminalReason::from_shared_code("cleanup_failed"),
            PublicTerminalReason::CleanupFailed
        );
    }

    #[test]
    fn deny_by_default_policy_disables_task_result_references() {
        let policy = LoadedPolicy {
            policy: cosh_types::audit::Policy {
                version: "1".to_owned(),
                default: Outcome::Deny,
                rules: Vec::new(),
            },
            source: PolicySource::UserFile("audit.toml".into()),
            policy_version: "fixture".to_owned(),
        };
        assert!(!PublicHeadlessRuntime::new(vec![policy], None).allows_task_result_read());
        assert!(PublicHeadlessRuntime::new(Vec::new(), None).allows_task_result_read());
    }

    #[test]
    fn policy_action_preserves_argv_and_other_arguments() {
        let action = public_policy_action(
            "run_command",
            &serde_json::json!({
                "program": "/bin/sh",
                "args": ["-c", "exit 7"],
                "timeout_ms": 25,
            }),
        );

        assert_eq!(action.target.as_deref(), Some("/bin/sh"));
        assert_eq!(
            action.args,
            vec![
                ("args".to_string(), "-c".to_string()),
                ("args".to_string(), "exit 7".to_string()),
                ("timeout_ms".to_string(), "25".to_string()),
            ]
        );
    }
}
