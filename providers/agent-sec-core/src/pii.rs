//! Shared CLI and daemon PII scanning for user and tool boundaries.

use crate::config::Severity;
use aw_exec::{CommandSpec, Limits};
use serde::Deserialize;
use serde_json::Value;
use std::{
    path::Path,
    sync::atomic::AtomicBool,
    time::{Duration, Instant},
};

/// Audit origin consumed by the public sec-core CLI.
#[derive(Clone, Copy, Debug)]
pub enum Source {
    /// Text submitted by a user before a model request.
    UserInput,
    /// Arguments before native tool execution.
    ToolInput,
    /// Model-visible content after native tool execution.
    ToolOutput,
}

impl Source {
    /// Public CLI spelling of this origin.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::UserInput => "user_input",
            Self::ToolInput => "tool_input",
            Self::ToolOutput => "tool_output",
        }
    }
}

/// A completed scan decision, without findings or original content.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Verdict {
    /// No configured PII risk was detected.
    Pass,
    /// The backend verdict meets the configured severity threshold.
    Risk,
}

/// Scan failure remains distinct from a completed risk decision.
#[derive(Debug, thiserror::Error)]
pub enum Error {
    /// A bounded scan could not produce a complete, valid decision.
    #[error("PII scan failed: {code}")]
    Scan {
        /// Stable error code; never contains input or scanner diagnostics.
        code: &'static str,
    },
}

impl Error {
    /// Stable, content-free Provider error code.
    pub fn code(&self) -> &'static str {
        match self {
            Self::Scan { code } => code,
        }
    }
}

impl From<&'static str> for Error {
    fn from(code: &'static str) -> Self {
        Self::Scan { code }
    }
}

#[derive(Deserialize)]
struct Finding {
    #[serde(rename = "type")]
    kind: String,
    span: std::ops::Range<usize>,
}

#[derive(Deserialize)]
struct ScanResult {
    ok: bool,
    verdict: String,
    summary: Value,
    #[serde(default)]
    redacted_text: Option<String>,
    #[serde(default)]
    findings: Vec<Finding>,
}

pub(super) struct ScannedText {
    severity: Option<Severity>,
    pub(super) ruleset_id: Option<String>,
    redacted_text: Option<String>,
    redacted_text_omitted: bool,
    findings: Vec<Finding>,
}

impl ScannedText {
    pub(super) fn verdict(&self, minimum: Severity) -> Verdict {
        if self.severity.is_some_and(|level| level >= minimum) {
            Verdict::Risk
        } else {
            Verdict::Pass
        }
    }

    // A single deny can trigger masking of every finding in a JSON slot.
    // Keep warning redactions for verification of individual decoded strings.
    pub(super) fn redaction(&self) -> Option<&str> {
        if self.severity.is_some() && !self.redacted_text_omitted {
            self.redacted_text.as_deref()
        } else {
            None
        }
    }

    pub(super) fn changed_redaction(&self, original: &str) -> Option<&str> {
        self.redaction()
            .filter(|text| !text.is_empty() && *text != original)
    }

    // V2 reports Unicode scalar offsets. A match can start inside an escape
    // (e.g. the 'n' before an email) or glue trailing escaped whitespace onto
    // a token, but every quoted finding must map to a decoded finding.
    pub(super) fn covers_quoted(&self, slot: &str, quoted: &Self) -> bool {
        if quoted.findings.is_empty() || self.findings.is_empty() {
            return false;
        }
        let decoded: std::collections::BTreeSet<_> = self
            .findings
            .iter()
            .map(|f| (&f.kind, f.span.start, f.span.end))
            .collect();
        let chars: Vec<char> = slot.chars().collect();
        let mut offsets = Vec::with_capacity(chars.len() + 1);
        offsets.push(1); // Skip the opening JSON quote.
        let mut offset = 1;
        for &ch in &chars {
            offset += match ch {
                '"' | '\\' | '\n' | '\t' | '\r' | '\u{8}' | '\u{c}' => 2,
                '\0'..='\u{1f}' => 6,
                _ => 1,
            };
            offsets.push(offset);
        }
        quoted.findings.iter().all(|f| {
            let start = offsets.partition_point(|&i| i < f.span.start);
            let end = offsets.partition_point(|&i| i < f.span.end);
            if f.span.start == 0 || start >= end || end > chars.len() {
                return false;
            }
            if offsets[end] == f.span.end && decoded.contains(&(&f.kind, start, end)) {
                return true;
            }
            let mut trimmed = end;
            while trimmed > start && matches!(chars[trimmed - 1], '\n' | '\r' | '\t') {
                trimmed -= 1;
                if decoded.contains(&(&f.kind, start, trimmed)) {
                    return true;
                }
            }
            false
        })
    }

    pub(super) fn covers_contextual(
        &self,
        prefix: &str,
        middle: Option<&str>,
        slot: &str,
        contextual: &Self,
    ) -> bool {
        if contextual.findings.is_empty() || self.findings.is_empty() {
            return false;
        }
        let decoded: std::collections::BTreeSet<_> = self
            .findings
            .iter()
            .map(|f| (&f.kind, f.span.start, f.span.end))
            .collect();
        let len = slot.chars().count();
        let first = prefix.chars().count() + 1;
        let second = middle.map(|mid| first + len + mid.chars().count() + 2);
        contextual.findings.iter().all(|f| {
            let base = if f.span.start >= first && f.span.end <= first + len {
                Some(first)
            } else {
                second.filter(|&s| f.span.start >= s && f.span.end <= s + len)
            };
            base.is_some_and(|b| decoded.contains(&(&f.kind, f.span.start - b, f.span.end - b)))
        })
    }
}

/// Scan all UTF-8 text within the remaining invocation budget.
///
/// Text travels only through stdin. The caller owns cancellation of the Provider
/// process; `aw-exec` owns the CLI process group and joins it before returning.
/// Findings, CLI diagnostics and backend redacted text never enter the result.
///
/// # Errors
/// Reports transport, deadline, backend and incomplete/malformed scan failures.
pub fn call(
    cli: &Path,
    socket: &Path,
    text: &str,
    source: Source,
    trace_context: &Value,
    timeout: Duration,
) -> Result<Verdict, Error> {
    Ok(scan_cli(cli, socket, text, source, trace_context, timeout, false)?.verdict(Severity::Warn))
}

pub(super) fn scan_cli(
    cli: &Path,
    socket: &Path,
    text: &str,
    source: Source,
    trace_context: &Value,
    timeout: Duration,
    redact_output: bool,
) -> Result<ScannedText, Error> {
    let deadline = Instant::now()
        .checked_add(timeout)
        .ok_or("invalid_budget")?;
    let timeout_ms = timeout.as_millis().min(u32::MAX as u128);
    if timeout_ms == 0 {
        return Err("deadline_exceeded".into());
    }
    let mut command = CommandSpec {
        program: cli.into(),
        args: vec![
            "--trace-context".into(),
            trace_context.to_string().into(),
            "--socket".into(),
            socket.into(),
            "--timeout-ms".into(),
            timeout_ms.to_string().into(),
            "scan-pii".into(),
            "--stdin".into(),
            "--format".into(),
            "json".into(),
            "--source".into(),
            source.as_str().into(),
        ],
        cwd: std::env::current_dir().map_err(|_| "cli_context_error")?,
        environment: std::env::vars_os().collect(),
    };
    if redact_output {
        command.args.push("--redact-output".into());
    }
    let output = aw_exec::run(
        &command,
        text.as_bytes(),
        Limits {
            input_bytes: aw_provider::MAX_MESSAGE_BYTES,
            stdout_bytes: if redact_output {
                crate::daemon_client::MAX_RESPONSE_FRAME_BYTES
            } else {
                1024 * 1024
            },
            stderr_bytes: 65536,
        },
        deadline,
        &AtomicBool::new(false),
    )
    .map_err(|error| match error {
        aw_exec::Error::DeadlineExceeded => "deadline_exceeded",
        aw_exec::Error::OutputLimit { .. } => "cli_output_limit",
        aw_exec::Error::Cleanup { .. } => "cli_cleanup_error",
        _ => "cli_transport_error",
    })?;
    if !output.status.success() {
        return Err("cli_failed".into());
    }
    let result: ScanResult =
        serde_json::from_slice(&output.stdout).map_err(|_| "invalid_scan_result")?;
    parse_result(result, source, text.len(), deadline)
}

/// Scans UTF-8 text directly over the bounded sec-core daemon Unix socket.
///
/// # Errors
/// Reports transport, deadline, peer-authentication, backend, and incomplete-scan failures.
pub fn call_daemon(
    socket: &Path,
    text: &str,
    source: Source,
    trace_context: &Value,
    timeout: Duration,
) -> Result<Verdict, Error> {
    Ok(scan_daemon(socket, text, source, trace_context, timeout, false)?.verdict(Severity::Warn))
}

pub(super) fn scan_daemon(
    socket: &Path,
    text: &str,
    source: Source,
    trace_context: &Value,
    timeout: Duration,
    redact_output: bool,
) -> Result<ScannedText, Error> {
    let deadline = Instant::now()
        .checked_add(timeout)
        .ok_or("invalid_budget")?;
    let params = serde_json::json!({
        "text": text,
        "source": source.as_str(),
        "includeLowConfidence": false,
        "rawEvidence": false,
        "redactOutput": redact_output,
        "maxBytes": null,
        "inputTruncated": false,
        "inputBytesScanned": null,
    });
    let request = crate::daemon_client::build_request("action.pii_scan", params, trace_context)?;
    let (encoded, _) = crate::daemon_client::encode_bounded_request(&request)?;
    let mut delay = Duration::from_millis(2);
    loop {
        let remaining = deadline.saturating_duration_since(Instant::now());
        let value = crate::daemon_client::exchange(socket, &encoded, remaining)?;
        let result: ScanResult =
            serde_json::from_value(value).map_err(|_| "invalid_scan_result")?;
        if result.ok
            || result.summary.get("error_type").and_then(Value::as_str) != Some("scan_busy")
        {
            return parse_result(result, source, text.len(), deadline);
        }
        // A busy scanner rejected admission before it started any scan.
        std::thread::sleep(delay.min(deadline.saturating_duration_since(Instant::now())));
        delay = (delay * 2).min(Duration::from_millis(10));
    }
}

fn parse_result(
    result: ScanResult,
    source: Source,
    text_len: usize,
    deadline: Instant,
) -> Result<ScannedText, Error> {
    if !result.ok {
        return Err("scan_error".into());
    }
    let summary = &result.summary;
    if summary["source"] != source.as_str()
        || summary["truncated"] != false
        || summary["bytes_scanned"].as_u64() != Some(text_len as u64)
        || summary
            .get("execution_status")
            .is_some_and(|s| s != "completed")
        || summary
            .get("coverage")
            .is_some_and(|s| s["status"] != "complete")
        || summary.get("custom_rules").is_some_and(|s| {
            !matches!(s["status"].as_str(), Some("absent" | "loaded"))
                || s["runtime_error_count"] != 0
                || s["budget_exhausted"] != false
                || s["truncated"] != false
        })
    {
        return Err("incomplete_pii_scan".into());
    }
    if Instant::now() >= deadline {
        return Err("deadline_exceeded".into());
    }
    let severity = match result.verdict.as_str() {
        "pass" => None,
        "warn" => Some(Severity::Warn),
        "deny" => Some(Severity::Deny),
        _ => return Err("invalid_scan_result".into()),
    };
    Ok(ScannedText {
        severity,
        findings: if summary.get("findings_truncated").is_none_or(|v| v == false)
            && summary["total"].as_u64() == Some(result.findings.len() as u64)
        {
            result.findings
        } else {
            Vec::new()
        },
        ruleset_id: match summary.get("ruleset_id") {
            None => None,
            Some(Value::String(id)) if !id.is_empty() => Some(id.clone()),
            Some(_) => return Err("invalid_scan_result".into()),
        },
        redacted_text: result.redacted_text,
        redacted_text_omitted: match summary.get("redacted_text_omitted") {
            None => false,
            Some(Value::Bool(omitted)) => *omitted,
            Some(_) => return Err("invalid_scan_result".into()),
        },
    })
}
