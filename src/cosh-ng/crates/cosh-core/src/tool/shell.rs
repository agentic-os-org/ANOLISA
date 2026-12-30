use std::borrow::Cow;
use std::sync::OnceLock;

use async_trait::async_trait;
use regex::{Captures, Regex};
use serde_json::Value;
use tokio::process::Command;

use crate::process::{
    output_with_timeout, output_with_timeout_session, OutputError, MAX_PIPE_OUTPUT_BYTES,
};
use crate::provider::sysom::credential_process::RECORD_START;

use super::{Tool, ToolContext, ToolKind, ToolResult};

pub struct ShellTool;

/// Executes exact argv as the calling account without providing a Cosh sandbox.
pub struct RunCommandTool;

#[async_trait]
impl Tool for RunCommandTool {
    fn name(&self) -> &str {
        "run_command"
    }

    fn description(&self) -> &str {
        "Run a program with an explicit argv array as the calling user. The host command is not sandboxed by Cosh."
    }

    fn parameters_schema(&self) -> Value {
        serde_json::json!({
            "type": "object",
            "properties": {
                "program": {"type": "string", "description": "Executable path or program name"},
                "args": {"type": "array", "items": {"type": "string"}},
                "timeout_ms": {"type": "integer", "description": "Optional timeout in milliseconds (default: 30000)"}
            },
            "required": ["program"]
        })
    }

    fn kind(&self) -> ToolKind {
        ToolKind::ShellExec
    }

    async fn invoke(&self, params: Value, ctx: &ToolContext) -> Result<ToolResult, String> {
        run_public_command(params, ctx, false)
            .await
            .map(|output| output.result)
    }
}

pub(crate) struct PublicCommandOutput {
    pub(crate) result: ToolResult,
    pub(crate) complete: bool,
    pub(crate) filtered: bool,
}

pub(crate) async fn run_public_command(
    params: Value,
    ctx: &ToolContext,
    redact_output: bool,
) -> Result<PublicCommandOutput, String> {
    let program = params
        .get("program")
        .and_then(Value::as_str)
        .filter(|program| !program.is_empty())
        .ok_or("run_command requires a non-empty 'program'")?;
    let args = params
        .get("args")
        .cloned()
        .unwrap_or_else(|| Value::Array(Vec::new()));
    let args = serde_json::from_value::<Vec<String>>(args)
        .map_err(|_| "run_command 'args' must be an array of strings".to_string())?;
    let timeout_ms = params
        .get("timeout_ms")
        .and_then(Value::as_u64)
        .unwrap_or(30_000);
    let mut command = Command::new(program);
    command.args(args).current_dir(&ctx.cwd);
    for name in [
        "DASHSCOPE_API_KEY",
        "OPENAI_API_KEY",
        "ALIBABA_CLOUD_ACCESS_KEY_ID",
        "ALIBABA_CLOUD_ACCESS_KEY_SECRET",
        "ALIBABA_CLOUD_SECURITY_TOKEN",
    ] {
        command.env_remove(name);
    }
    let output = output_with_timeout_session(
        command,
        std::time::Duration::from_millis(timeout_ms),
        ctx.cleanup_failure(),
    )
    .await;
    match output {
        Ok(output) => {
            if redact_output {
                tokio::task::spawn_blocking(move || format_public_command_output(output, true))
                    .await
                    .map_err(|_| "failed to process command output".to_owned())
            } else {
                Ok(format_public_command_output(output, false))
            }
        }
        Err(OutputError::Timeout) => Ok(PublicCommandOutput {
            result: ToolResult::error(format!("Command timed out after {timeout_ms}ms")),
            complete: false,
            filtered: false,
        }),
        Err(OutputError::Cleanup(error)) => Err(format!(
            "cleanup_failed: process group cleanup failed: {error}"
        )),
        Err(error) => Err(format!("failed to execute command: {error}")),
    }
}

fn format_public_command_output(
    output: crate::process::BoundedOutput,
    redact_output: bool,
) -> PublicCommandOutput {
    let (stdout, stdout_credentials) = credential_safe_output(&output.stdout);
    let (stderr, stderr_credentials) = credential_safe_output(&output.stderr);
    let (stdout, stdout_redacted) = redact_command_stream(
        stdout,
        redact_output,
        stdout_credentials.then_some(&output.stdout),
    );
    let (stderr, stderr_redacted) = redact_command_stream(
        stderr,
        redact_output,
        stderr_credentials.then_some(&output.stderr),
    );
    let capture_truncated = output.stdout_truncated || output.stderr_truncated;
    let drain_timed_out = output.drain_timed_out;
    let mut text = String::new();
    if capture_truncated {
        text.push_str("command output exceeded the 32 MiB pipe limit; the session was killed\n");
    }
    if drain_timed_out {
        text.push_str("command output drain timed out; showing the collected head\n");
    }
    text.push_str(&stdout);
    if !stderr.is_empty() {
        text.push_str("\n[stderr]\n");
        text.push_str(&stderr);
    }
    let exit_code = output.status.code();
    text.push_str(&format!("\n[exit code: {}]\n", exit_code.unwrap_or(-1)));
    PublicCommandOutput {
        result: ToolResult {
            output: text,
            exit_code,
            is_error: !output.status.success()
                || capture_truncated
                || drain_timed_out
                || stdout_credentials
                || stderr_credentials,
        },
        complete: !capture_truncated
            && !drain_timed_out
            && (!redact_output
                || (decoded_completely(&output.stdout) && decoded_completely(&output.stderr))),
        filtered: stdout_credentials || stderr_credentials || stdout_redacted || stderr_redacted,
    }
}

fn redact_command_stream<'a>(
    text: Cow<'a, str>,
    enabled: bool,
    original_bytes: Option<&[u8]>,
) -> (Cow<'a, str>, bool) {
    if enabled {
        if let Some(original) = original_bytes.and_then(|bytes| std::str::from_utf8(bytes).ok()) {
            let redacted = crate::redaction::redact_log_stream(original);
            let (safe, _) = credential_safe_output(redacted.as_bytes());
            return (Cow::Owned(safe.into_owned()), true);
        }
        let redacted = crate::redaction::redact_log_stream(&text);
        if redacted != text {
            return (Cow::Owned(redacted), true);
        }
    }
    (text, false)
}

#[async_trait]
impl Tool for ShellTool {
    fn name(&self) -> &str {
        "shell"
    }

    fn description(&self) -> &str {
        "Execute a shell command and return its output. Use this to run commands, scripts, and system utilities."
    }

    fn parameters_schema(&self) -> Value {
        serde_json::json!({
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": "The shell command to execute"
                },
                "timeout_ms": {
                    "type": "integer",
                    "description": "Optional timeout in milliseconds (default: 30000)"
                }
            },
            "required": ["command"]
        })
    }

    fn kind(&self) -> ToolKind {
        ToolKind::ShellExec
    }

    async fn invoke(&self, params: Value, ctx: &ToolContext) -> Result<ToolResult, String> {
        let command = params
            .get("command")
            .and_then(|v| v.as_str())
            .ok_or("missing 'command' parameter")?;

        let timeout_ms = params
            .get("timeout_ms")
            .and_then(|v| v.as_u64())
            .unwrap_or(30_000);

        let mut cmd = Command::new("sh");
        cmd.arg("-c").arg(command).current_dir(&ctx.cwd);

        // Deadline-bounded execution with process-group cleanup: a bare
        // tokio::time::timeout would leak the child's process tree. Output
        // collection is size-capped so a runaway command cannot exhaust
        // memory before the deadline (issue #2841).
        let result =
            output_with_timeout(cmd, None, std::time::Duration::from_millis(timeout_ms)).await;

        match result {
            Ok(output) => Ok(format_shell_output(output)),
            Err(OutputError::Timeout) => Ok(ToolResult::error(format!(
                "Command timed out after {timeout_ms}ms"
            ))),
            Err(e) => Err(format!("Failed to execute command: {e}")),
        }
    }
}

fn format_shell_output(output: crate::process::BoundedOutput) -> ToolResult {
    let truncated = output.stdout_truncated || output.stderr_truncated;
    // Each pipe is already capped at MAX_PIPE_OUTPUT_BYTES by the
    // capture layer; the context budget is applied uniformly by
    // the engine-level truncator after this tool returns. Bound the
    // decoded size too, so binary output cannot reintroduce the
    // exhaustion the byte cap just removed.
    let (stdout, stdout_credentials) = credential_safe_output(&output.stdout);
    let (stderr, stderr_credentials) = credential_safe_output(&output.stderr);
    let exit_code = output.status.code().unwrap_or(-1);

    // Sized up front: growing into a full pipe's worth of text
    // would otherwise keep the old and new buffers alive across
    // each doubling.
    let mut result_text = String::with_capacity(stdout.len() + stderr.len() + 512);
    if output.drain_timed_out {
        result_text.push_str("[command output drain timed out; showing the collected head]\n");
    }
    if truncated {
        // Placed first so the engine-level truncator (which keeps
        // the head) cannot drop the explanation.
        let pipe_name = if output.stdout_truncated && output.stderr_truncated {
            "shell stdout and stderr"
        } else if output.stdout_truncated {
            "shell stdout"
        } else {
            "shell stderr"
        };
        result_text.push_str(&format!(
            "[{pipe_name} exceeded the {MAX_PIPE_OUTPUT_BYTES}-byte \
             limit; the process group was killed and only the \
             beginning of the output is shown. Rerun the command \
             with a narrower filter (for example `... | tail -c \
             20000`) or redirect output to a file and read it in \
             chunks.]\n\n"
        ));
    }
    let has_output = !stdout.is_empty() || !stderr.is_empty();
    if truncated || output.drain_timed_out || (has_output && !output.status.success()) {
        // The provider message has no error flag, so this text is the only
        // place the model can learn that the command failed.
        result_text.push_str(&format!("[exit code: {exit_code}]\n"));
    }
    if !stdout.is_empty() {
        result_text.push_str(&stdout);
    }
    if !stderr.is_empty() {
        if !result_text.is_empty() {
            result_text.push('\n');
        }
        result_text.push_str("[stderr]\n");
        result_text.push_str(&stderr);
    }
    if result_text.is_empty() {
        result_text = format!("(exit code: {exit_code})");
    }

    ToolResult {
        output: result_text,
        exit_code: output.status.code(),
        is_error: !output.status.success()
            || truncated
            || output.drain_timed_out
            || stdout_credentials
            || stderr_credentials,
    }
}

fn decoded_completely(bytes: &[u8]) -> bool {
    bytes.len() <= MAX_PIPE_OUTPUT_BYTES / 3 || std::str::from_utf8(bytes).is_ok()
}

fn credential_safe_output(bytes: &[u8]) -> (Cow<'_, str>, bool) {
    let text = decode_within_limit(bytes, MAX_PIPE_OUTPUT_BYTES);
    if !text.contains(RECORD_START)
        && !text.contains("\"sts_token\"")
        && !text.contains("\"access_key_secret\"")
    {
        return (text, false);
    }
    let mut filtered = String::new();
    let mut cursor = 0;
    for (start, _) in text.match_indices('{') {
        if start < cursor {
            continue;
        }
        let candidate = &text[start..];
        let first_field = candidate[1..].trim_start();
        if ![
            "\"mode\"",
            "\"access_key_id\"",
            "\"access_key_secret\"",
            "\"sts_token\"",
        ]
        .into_iter()
        .any(|field| first_field.starts_with(field))
        {
            continue;
        }
        let mut records = serde_json::Deserializer::from_str(candidate).into_iter::<Value>();
        let len = match records.next() {
            Some(Ok(record))
                if record["mode"] == "StsToken"
                    && record["access_key_id"].is_string()
                    && record["access_key_secret"].is_string()
                    && record["sts_token"].is_string() =>
            {
                records.byte_offset()
            }
            // The producer writes this prefix before any credential bytes.
            Some(Err(_)) if candidate.starts_with(RECORD_START) => {
                candidate.find('\n').unwrap_or(candidate.len())
            }
            _ => continue,
        };
        filtered.push_str(&text[cursor..start]);
        filtered.push_str("[ECS credential record removed]");
        cursor = start + len;
    }
    let text = if cursor == 0 {
        text
    } else {
        filtered.push_str(&text[cursor..]);
        Cow::Owned(filtered)
    };
    match mask_external_credential_fields(&text) {
        Some(masked) => (Cow::Owned(masked), true),
        None => (text, cursor != 0),
    }
}

fn mask_external_credential_fields(text: &str) -> Option<String> {
    let has_secret = text.contains("\"access_key_secret\"");
    if !has_secret && !text.contains("\"sts_token\"") {
        return None;
    }
    let has_credential_shape = has_secret || text.contains("\"StsToken\"");
    static FIELDS: OnceLock<Regex> = OnceLock::new();
    let fields = FIELDS.get_or_init(|| {
        Regex::new(
            r#"(?P<prefix>"(?:access_key_id|access_key_secret|sts_token)"[ \t\r\n]*:[ \t\r\n]*")(?P<value>(?:\\[^\r\n]|[^"\\\r\n])*)(?:(?P<close>")|(?:\\)?(?P<line>\r\n?|\n|\z))"#,
        )
        .unwrap_or_else(|_| unreachable!("static External credential pattern must compile"))
    });
    let masked = fields.replace_all(text, |fields: &Captures<'_>| {
        let close = fields.name("close");
        let clipped = close.is_none_or(|quote| {
            text[quote.end()..]
                .trim_start_matches(|ch: char| ch.is_ascii_whitespace() || ch == ',')
                .is_empty()
        });
        if (has_credential_shape || clipped) && !fields["value"].is_empty() {
            let terminator = close
                .or_else(|| fields.name("line"))
                .map_or("", |end| end.as_str());
            let marker = if fields["value"].len() < "<redacted>".len() {
                "*"
            } else {
                "<redacted>"
            };
            format!("{}{marker}{terminator}", &fields["prefix"])
        } else {
            fields[0].to_owned()
        }
    });
    (masked.as_ref() != text).then(|| masked.into_owned())
}

/// Decodes captured output as UTF-8 with lossy replacement, keeping the decoded
/// text within `max_bytes`.
///
/// Valid UTF-8 is borrowed, so the common case copies nothing and keeps every
/// captured byte. Invalid bytes each expand into a three-byte U+FFFD, so a pipe
/// full of binary data would otherwise triple while being decoded and undo the
/// capture-side cap; that path decodes only the prefix that fits the limit even
/// at the worst-case expansion. Bytes dropped there are orders of magnitude
/// past what the engine-level truncator keeps.
fn decode_within_limit(bytes: &[u8], max_bytes: usize) -> Cow<'_, str> {
    match std::str::from_utf8(bytes) {
        Ok(text) => Cow::Borrowed(text),
        Err(_) => {
            // U+FFFD is three bytes wide, so a third of the budget cannot
            // overflow it no matter how the input decodes. Splitting a
            // multibyte sequence here is harmless: the fragment becomes one
            // more replacement character.
            let head = &bytes[..bytes.len().min(max_bytes / 3)];
            String::from_utf8_lossy(head)
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::path::PathBuf;

    #[test]
    fn retained_json_stream_redacts_outer_fields_and_nested_credentials() {
        let cookie = "fixture-cookie-value";
        let key = "fixture-key-value";
        let stdout = serde_json::json!({
            "Cookie": cookie,
            "nested": {
                "mode": "StsToken",
                "access_key_id": "fixture-id",
                "access_key_secret": key,
                "sts_token": "fixture-sts-value"
            },
            "diagnostic": "late evidence"
        })
        .to_string();
        for prefix in ["", "diagnostic header\n"] {
            let formatted = format_public_command_output(
                crate::process::BoundedOutput {
                    status: std::process::ExitStatus::default(),
                    stdout: format!("{prefix}{stdout}").into_bytes(),
                    stderr: Vec::new(),
                    stdout_truncated: false,
                    stderr_truncated: false,
                    drain_timed_out: false,
                },
                true,
            );
            assert!(formatted.filtered);
            assert_eq!(formatted.result.exit_code, Some(0));
            assert!(formatted.result.output.contains("late evidence"));
            assert!(
                !formatted.result.output.contains(cookie),
                "cookie survived redaction with prefix {prefix:?}"
            );
            assert!(!formatted.result.output.contains(key));
        }
    }

    #[test]
    fn drain_timeout_keeps_shell_output_head_and_reaped_exit_status() {
        let output = format_shell_output(crate::process::BoundedOutput {
            status: std::process::ExitStatus::default(),
            stdout: b"collected head".to_vec(),
            stderr: b"partial diagnostic".to_vec(),
            stdout_truncated: true,
            stderr_truncated: false,
            drain_timed_out: true,
        });
        assert!(output.is_error);
        assert_eq!(output.exit_code, Some(0));
        assert!(output.output.contains("drain timed out"));
        assert!(output.output.contains("collected head"));
        assert!(output.output.contains("partial diagnostic"));
        assert!(output.output.contains("[exit code: 0]"));
    }

    fn test_ctx() -> ToolContext {
        let root = std::env::current_dir().unwrap_or_else(|_| PathBuf::from("/tmp"));
        ToolContext::new(root.clone(), "test".to_string(), root)
    }

    #[tokio::test]
    async fn shell_echo() {
        let tool = ShellTool;
        let result = tool
            .invoke(serde_json::json!({"command": "echo hello"}), &test_ctx())
            .await
            .unwrap();
        assert!(!result.is_error);
        assert!(result.output.contains("hello"));
    }

    #[tokio::test]
    async fn shell_exit_code() {
        let tool = ShellTool;
        let result = tool
            .invoke(serde_json::json!({"command": "false"}), &test_ctx())
            .await
            .unwrap();
        assert!(result.is_error);
    }

    /// The provider message carries only the text, so a failure that printed
    /// something must state its status there, ahead of the output the
    /// engine-level truncator may cut.
    #[tokio::test]
    async fn shell_failure_with_output_reports_exit_code_first() {
        for (command, expected) in [
            (
                "echo out; echo err >&2; exit 3",
                "[exit code: 3]\nout\n\n[stderr]\nerr\n",
            ),
            // Death by signal has no exit code; `run_command` prints -1 too.
            ("echo out; kill -9 $$", "[exit code: -1]\nout\n"),
            // Already reported before: must not be printed twice.
            ("exit 3", "(exit code: 3)"),
        ] {
            let result = ShellTool
                .invoke(serde_json::json!({"command": command}), &test_ctx())
                .await
                .unwrap();
            assert!(result.is_error, "{command}");
            assert_eq!(result.output, expected, "{command}");
        }

        let success = ShellTool
            .invoke(
                serde_json::json!({"command": "echo out; echo err >&2"}),
                &test_ctx(),
            )
            .await
            .unwrap();
        assert!(!success.is_error);
        assert_eq!(success.output, "out\n\n[stderr]\nerr\n");
    }

    #[tokio::test]
    async fn shell_stderr() {
        let tool = ShellTool;
        let result = tool
            .invoke(serde_json::json!({"command": "echo err >&2"}), &test_ctx())
            .await
            .unwrap();
        assert!(result.output.contains("err"));
        assert!(result.output.contains("[stderr]"));
    }

    #[tokio::test]
    async fn shell_timeout() {
        let tool = ShellTool;
        let result = tool
            .invoke(
                serde_json::json!({"command": "sleep 60", "timeout_ms": 200}),
                &test_ctx(),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        assert_eq!(result.exit_code, None);
        assert!(result.output.contains("timed out"));
    }

    #[cfg(unix)]
    #[tokio::test]
    async fn shell_timeout_kills_process_group() {
        use crate::process::test_support::*;

        let _fixture_guard = exclusive_process_tree_test().await;
        let dir = tempfile::tempdir().unwrap();
        let marker = dir.path().join("marker");
        let pid_file = dir.path().join("pids");
        let command = leak_script(&marker, &pid_file);

        let tool = ShellTool;
        let result = tool
            .invoke(
                serde_json::json!({"command": command, "timeout_ms": 300}),
                &test_ctx(),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        assert!(result.output.contains("timed out"));

        let pids = read_pids(&pid_file);
        let _cleanup = PidCleanup(pids.clone());
        for pid in &pids {
            assert_process_gone(*pid);
        }
        release_marker_probe(&marker);
        assert!(!marker.exists(), "grandchild survived the tool timeout");
    }

    #[tokio::test]
    async fn shell_output_over_limit_returns_notice_and_partial_output() {
        let tool = ShellTool;
        let result = tool
            .invoke(
                serde_json::json!({
                    "command": format!("head -c {} /dev/zero", MAX_PIPE_OUTPUT_BYTES + 1),
                    "timeout_ms": 30_000
                }),
                &test_ctx(),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        let head: String = result.output.chars().take(200).collect();
        assert!(
            result.output.contains("exceeded the 33554432-byte limit"),
            "expected truncation notice, got: {head}"
        );
        assert!(result.output.contains("tail -c"));
        assert_eq!(result.output.matches("[exit code: ").count(), 1);
        // The tool hands the engine the full collected head (each pipe is
        // capped at MAX_PIPE_OUTPUT_BYTES) and lets the engine-level
        // truncator apply the context budget uniformly.
        assert!(result.output.len() >= MAX_PIPE_OUTPUT_BYTES);
    }

    #[tokio::test]
    async fn shell_binary_output_over_limit_does_not_inflate() {
        // Companion to the /dev/zero case above, which is valid UTF-8 and so
        // never exercises lossy replacement. Random bytes make the decoder
        // substitute U+FFFD, the path that used to triple the capture.
        let tool = ShellTool;
        let result = tool
            .invoke(
                serde_json::json!({
                    "command": format!("head -c {} /dev/urandom", MAX_PIPE_OUTPUT_BYTES + 1),
                    "timeout_ms": 30_000
                }),
                &test_ctx(),
            )
            .await
            .unwrap();
        assert!(result.is_error);
        assert!(result.output.contains("exceeded the 33554432-byte limit"));
        assert!(
            result.output.len() <= MAX_PIPE_OUTPUT_BYTES + 1024,
            "decoded output grew to {} bytes from a {MAX_PIPE_OUTPUT_BYTES}-byte cap",
            result.output.len()
        );
    }

    #[test]
    fn valid_utf8_is_borrowed_and_kept_whole() {
        let decoded = decode_within_limit(b"plain output\n", MAX_PIPE_OUTPUT_BYTES);
        assert!(matches!(decoded, Cow::Borrowed(_)));
        assert_eq!(decoded, "plain output\n");
    }

    #[test]
    fn invalid_bytes_cannot_expand_past_the_limit() {
        // 0xff is never a valid lead byte, so every byte would become a
        // three-byte U+FFFD if the decode were unbounded.
        let decoded = decode_within_limit(&[0xff; 300], 99);
        assert_eq!(decoded.len(), 99);
        assert!(decoded.chars().all(|c| c == '\u{fffd}'));
    }

    #[tokio::test]
    async fn shell_missing_command() {
        let tool = ShellTool;
        let result = tool.invoke(serde_json::json!({}), &test_ctx()).await;
        assert!(result.is_err());
    }
}

#[cfg(test)]
mod credentials_tests {
    use super::*;

    const STS: &str = r#"{"mode":"StsToken","access_key_id":"example-id","access_key_secret":"example-secret","sts_token":"example-ticket"}"#;

    #[tokio::test]
    async fn credential_process_records_stay_out_of_agent_tool_results() {
        let root = std::env::current_dir().expect("test workspace");
        let context = ToolContext::new(root.clone(), "test".into(), root);
        let clipped = STS.split_once("-secret").unwrap().0;
        let output = format!("business-result\nlog-prefix: {STS} log-suffix\nclipped: {clipped}");
        let args = serde_json::json!({"program": "printf", "args": ["%s", output]});
        let shell = serde_json::json!({"command": format!("printf '%s' '{output}' >&2")});
        for result in [
            RunCommandTool.invoke(args, &context).await.unwrap(),
            ShellTool.invoke(shell, &context).await.unwrap(),
        ] {
            assert!(result.is_error);
            assert!(result.output.contains("business-result"));
            assert!(result
                .output
                .contains("log-prefix: [ECS credential record removed] log-suffix"));
            assert!(result
                .output
                .contains("clipped: [ECS credential record removed]"));
            for value in ["example-id", "example-secret", "example-ticket"] {
                assert!(!result.output.contains(value));
            }
        }
    }

    #[test]
    fn truncation_cannot_expose_any_credential_bytes() {
        let value_start = STS.find("example-id").unwrap();
        for end in value_start + 1..STS.len() {
            let (output, removed) = credential_safe_output(&STS.as_bytes()[..end]);
            assert!(removed, "credential record cut at byte {end}");
            assert_eq!(output, "[ECS credential record removed]");
        }
    }

    #[test]
    fn formatted_external_records_are_removed_but_other_json_is_preserved() {
        let ordinary = r#"{"mode":"Regular","sts_token":"result"}"#;
        let reordered = r#"{ "access_key_id": "example-id", "access_key_secret": "example-secret", "mode": "StsToken", "sts_token": "example-ticket" }"#;
        let input = format!("prefix {ordinary} and {reordered} suffix");
        let (output, removed) = credential_safe_output(input.as_bytes());
        assert!(removed);
        assert_eq!(
            output,
            format!("prefix {ordinary} and [ECS credential record removed] suffix")
        );
        assert_eq!(
            credential_safe_output(ordinary.as_bytes()),
            (Cow::Borrowed(ordinary), false)
        );
    }

    #[test]
    fn pretty_printed_external_records_are_removed() {
        let record: Value = serde_json::from_str(STS).unwrap();
        let pretty = serde_json::to_string_pretty(&record).unwrap();
        let input = format!("before\nexternal credentials: {pretty}\nafter");
        let (output, removed) = credential_safe_output(input.as_bytes());
        assert!(removed);
        assert_eq!(
            output,
            "before\nexternal credentials: [ECS credential record removed]\nafter"
        );
    }

    #[test]
    fn external_credentials_are_redacted_after_leading_metadata() {
        let decorated = STS.replacen('{', r#"{"region":"test-region","#, 1);
        let input = format!(r#"prefix {decorated} suffix {{"business":"visible"}}"#);
        let (output, removed) = credential_safe_output(input.as_bytes());
        assert!(removed);
        assert!(output.contains("prefix"));
        assert!(output.contains(r#""region":"test-region""#));
        assert!(output.contains(r#"suffix {"business":"visible"}"#));
        for value in ["example-id", "example-secret", "example-ticket"] {
            assert!(!output.contains(value));
        }
    }

    #[test]
    fn credential_clipped_by_a_log_line_is_redacted() {
        for newline in ["\n", "\r\n", "\r"] {
            let captured = format!(
                "credential record: {{\n  \"access_key_secret\": \"clipped-value{newline}business-result"
            );
            let (output, removed) = credential_safe_output(captured.as_bytes());
            assert!(removed);
            assert_eq!(
                output,
                format!("credential record: {{\n  \"access_key_secret\": \"<redacted>{newline}business-result")
            );
        }
    }

    #[test]
    fn incomplete_reordered_credentials_are_redacted() {
        let clipped =
            "business-result\ncredential record: {\n  \"access_key_secret\": \"clipped-value\\";
        let (output, removed) = credential_safe_output(clipped.as_bytes());
        assert!(removed);
        assert_eq!(
            output,
            "business-result\ncredential record: {\n  \"access_key_secret\": \"<redacted>"
        );

        let clipped = "business-result\ncredential record: {\n  \"sts_token\": \"cut-ticket";
        let (output, removed) = credential_safe_output(clipped.as_bytes());
        assert!(removed);
        assert_eq!(
            output,
            "business-result\ncredential record: {\n  \"sts_token\": \"<redacted>"
        );
    }
}
