//! Tool-specific PII policy; Adapter projections authorize the replaceable slot.

mod download;

use crate::{
    admitted,
    config::{Config, Mode, OutputMode, Pii, Severity},
    pii::{self, Source, Verdict},
    trace_context,
};
use serde_json::{json, Value};
use std::{cell::RefCell, path::Path, time::Duration};

pub(super) const WITHHELD: &str = "Sensitive data detected by AW; content withheld.";

pub(super) fn invoke(
    request: &Value,
    config: &Config,
    transport: crate::Transport,
    cli: &Path,
    socket: &Path,
    remaining: impl Fn() -> Result<Duration, &'static str>,
) -> Result<serde_json::Map<String, Value>, &'static str> {
    let policy = config.pii.as_ref().ok_or("pii_not_configured")?;
    let event = &request["event"];
    let operation = request["operation"].as_str();
    let (value, source, enforcing, action) = match (operation, event["name"].as_str()) {
        (Some("scan_tool_input"), Some("tool.before")) => (
            event["tool"].get("input").ok_or("invalid_tool_input")?,
            Source::ToolInput,
            policy.input_mode == Mode::Block,
            "block",
        ),
        (Some("scan_tool_output"), Some("tool.after")) => {
            let enforcing = matches!(
                policy.output_mode,
                OutputMode::ReplaceResult | OutputMode::Mask
            );
            let result = event["tool"].get("result").ok_or("invalid_tool_result")?;
            (result, Source::ToolOutput, enforcing, "replace_result")
        }
        (Some("check_final_tool_output"), Some("security.violation")) => (
            event["tool"].get("result").ok_or("invalid_tool_result")?,
            Source::ToolOutput,
            true,
            "block",
        ),
        _ => return Err("unsupported_operation_event"),
    };
    if enforcing && !admitted(request, action) {
        return Err("effect_not_admitted");
    }
    let output = operation == Some("scan_tool_output");
    if output
        && event["tool"]["name"]
            .as_str()
            .is_some_and(|name| policy.output_exempt_tools.iter().any(|tool| tool == name))
    {
        if !admitted(request, "observe") {
            return Err("effect_not_admitted");
        }
        return Ok(crate::effect_fields(request, "observe", "pii_tool_exempt"));
    }
    let projection = &event["tool"]["result_projection"];
    let slot = projection["text"].as_str();
    let prepared = if output {
        download::prepare(value, slot, &policy.output_exempt_url_hosts)
    } else {
        None
    };
    let (value, slot) = match &prepared {
        Some((result, text)) => (result, text.as_deref().or(slot)),
        None => (value, slot),
    };
    let trace = trace_context::from_event(event);
    let masking = output && policy.output_mode == OutputMode::Mask;
    let first_ruleset: RefCell<Option<Option<String>>> = RefCell::new(None);
    let scan = |text: &str, redact_output: bool| {
        let budget = remaining()?;
        let report = match transport {
            crate::Transport::Cli => {
                pii::scan_cli(cli, socket, text, source, &trace, budget, redact_output)
            }
            crate::Transport::Daemon => {
                pii::scan_daemon(socket, text, source, &trace, budget, redact_output)
            }
        }
        .map_err(|error| error.code())?;
        if masking && report.ruleset_id.is_none() {
            return Err("missing_ruleset_id");
        }
        let mut first = first_ruleset.borrow_mut();
        if first.get_or_insert_with(|| report.ruleset_id.clone()) != &report.ruleset_id {
            return Err("ruleset_changed");
        }
        Ok(report)
    };
    let check = |text: &str| Ok(scan(text, false)?.verdict(policy.min_severity));
    let ScanOutcome {
        verdict,
        serialized_json_risk,
    } = scan_value(value, &check)?;
    let effect = if enforcing && verdict == Verdict::Risk {
        action
    } else {
        "observe"
    };
    if !admitted(request, effect) {
        return Err("effect_not_admitted");
    }
    let mut effect = json!({"type":effect, "reason_code": if verdict == Verdict::Risk {"pii_risk"} else {"pii_pass"}});
    if verdict == Verdict::Risk && enforcing {
        let text = if output {
            let slot = slot.ok_or("unsupported_pii_result")?;
            if let Some(paths) = projection.get("text_paths") {
                let text = paired_replacement(
                    value,
                    slot,
                    paths,
                    policy,
                    serialized_json_risk,
                    &check,
                    |text| scan(text, true),
                )?;
                if prepared.is_some() && text != WITHHELD {
                    download::restore(slot, text)?
                } else {
                    text
                }
            } else {
                replacement(
                    value,
                    slot,
                    policy,
                    serialized_json_risk,
                    prepared.is_some(),
                    &check,
                    |text| scan(text, true),
                )?
            }
        } else {
            WITHHELD.into()
        };
        effect["text"] = Value::String(text);
    }
    Ok(serde_json::Map::from_iter([
        ("input_digest".into(), request["input_digest"].clone()),
        ("effects".into(), json!([effect])),
    ]))
}

struct FullRedaction {
    text: String,
    report: pii::ScannedText,
    compare_slot: bool,
}

// A decoded deny can trigger masking when the JSON scan sees only a warning.
// Check retained fields and slot coverage for every finding, including warnings.
fn full_redaction(
    raw: &str,
    report: pii::ScannedText,
    minimum: Severity,
    serialized_risk: bool,
) -> Result<Option<FullRedaction>, &'static str> {
    let compare_slot = report.verdict(minimum) == Verdict::Risk;
    if serialized_risk && !compare_slot {
        return Err("unsupported_pii_result");
    }
    if report.verdict(Severity::Warn) == Verdict::Pass {
        return Ok(None);
    }
    let text = report
        .changed_redaction(raw)
        .ok_or("unsupported_pii_result")?
        .to_owned();
    Ok(Some(FullRedaction {
        text,
        report,
        compare_slot,
    }))
}

// Explicit aliases must agree. The complete original is scanned in serialized
// context too: removing an alias before this check could conceal a retained risk.
fn paired_replacement(
    result: &Value,
    slot: &str,
    paths: &Value,
    policy: &Pii,
    serialized_risk: bool,
    check: &impl Fn(&str) -> Result<Verdict, &'static str>,
    redact: impl Fn(&str) -> Result<pii::ScannedText, &'static str>,
) -> Result<String, &'static str> {
    let [a, b] = paths.as_array().ok_or("unsupported_pii_result")?.as_slice() else {
        return Err("unsupported_pii_result");
    };
    let paths = [
        a.as_str().ok_or("unsupported_pii_result")?,
        b.as_str().ok_or("unsupported_pii_result")?,
    ];
    let write = |value: &mut Value, text: &str| -> Result<(), &'static str> {
        for path in paths {
            let field = value.pointer_mut(path).ok_or("unsupported_pii_result")?;
            if !field.is_string() {
                return Err("unsupported_pii_result");
            }
            *field = json!(text);
        }
        Ok(())
    };
    if paths[0] == paths[1]
        || paths
            .iter()
            .any(|p| result.pointer(p).and_then(Value::as_str) != Some(slot))
    {
        return Err("unsupported_pii_result");
    }
    let mut retained = result.clone();
    write(&mut retained, "")?;
    if scan_value(&retained, check)?.verdict == Verdict::Risk {
        return Err("unsupported_pii_result");
    }

    let raw = result.to_string();
    let decoded = (policy.output_mode == OutputMode::Mask)
        .then(|| redact(slot))
        .transpose()?;
    let candidate = decoded.as_ref().and_then(|r| r.changed_redaction(slot));
    let mut text = candidate.unwrap_or(WITHHELD);
    if policy.output_mode == OutputMode::Mask || serialized_risk {
        let full = full_redaction(&raw, redact(&raw)?, policy.min_severity, serialized_risk)?;
        let quoted = serde_json::to_string(slot).map_err(|_| "unsupported_pii_result")?;
        let mut marked = result.clone();
        for path in paths {
            *marked.pointer_mut(path).ok_or("unsupported_pii_result")? = Value::Null;
        }
        let context = SlotContext::new(&raw, marked, slot, &quoted, true)?;
        if !context.agrees(
            candidate,
            decoded.as_ref(),
            full,
            policy.min_severity,
            check,
            &redact,
        )? {
            text = WITHHELD;
        }
    }
    loop {
        write(&mut retained, text)?;
        if retained.to_string().len() <= aw_provider::MAX_MESSAGE_BYTES
            && scan_value(&retained, check)?.verdict != Verdict::Risk
        {
            return Ok(text.into());
        }
        if text == WITHHELD {
            return Err("unsupported_pii_result");
        }
        text = WITHHELD;
    }
}

fn replacement(
    result: &Value,
    slot: &str,
    policy: &Pii,
    serialized_json_risk: bool,
    shielded: bool,
    check: &impl Fn(&str) -> Result<Verdict, &'static str>,
    redact: impl Fn(&str) -> Result<pii::ScannedText, &'static str>,
) -> Result<String, &'static str> {
    let raw_json = (!result.is_string()).then(|| result.to_string());
    let whole_projection = raw_json.as_deref() == Some(slot);
    let mut envelope = if whole_projection {
        Value::Null
    } else {
        result.clone()
    };
    if !whole_projection && replace_slot(&mut envelope, slot, &Value::String(String::new())) != 1 {
        return Err("unsupported_pii_result");
    }
    if scan_value(&envelope, check)?.verdict == Verdict::Risk {
        return Err("unsupported_pii_result");
    }
    if policy.output_mode != OutputMode::Mask {
        return Ok(WITHHELD.into());
    }
    let decoded = redact(slot)?;
    let mut candidate = decoded.changed_redaction(slot).map(str::to_owned);
    if let Some(text) = &candidate {
        if text.len() >= aw_provider::MAX_MESSAGE_BYTES || check(text)? == Verdict::Risk {
            candidate = None;
        }
    }
    let text = if let Some(raw) = raw_json.filter(|_| !whole_projection) {
        let mut marked = result.clone();
        replace_slot(&mut marked, slot, &Value::Null);
        let quoted = serde_json::to_string(slot).map_err(|_| "unsupported_pii_result")?;
        let context = SlotContext::new(&raw, marked, slot, &quoted, false)?;
        // Even the fixed notice retains fields outside this slot.
        let full = full_redaction(
            &raw,
            redact(&raw)?,
            policy.min_severity,
            serialized_json_risk,
        )?;
        if !context.agrees(
            candidate.as_deref(),
            Some(&decoded),
            full,
            policy.min_severity,
            check,
            &redact,
        )? {
            return Ok(WITHHELD.into());
        }
        let Some(text) = candidate else {
            return Ok(WITHHELD.into());
        };
        let quoted = serde_json::to_string(&text).map_err(|_| "unsupported_pii_result")?;
        let reconstructed = context.render(&quoted);
        if reconstructed.len() > aw_provider::MAX_MESSAGE_BYTES
            || check(&reconstructed)? == Verdict::Risk
        {
            return Ok(WITHHELD.into());
        }
        text
    } else if let Some(text) = candidate {
        text
    } else {
        return Ok(WITHHELD.into());
    };
    if whole_projection {
        let Ok(mut decoded) = aw_provider::view::decode(text.as_bytes()) else {
            return Ok(WITHHELD.into());
        };
        // Restoring keys in decoded leaves must preserve the scanned JSON encoding.
        if shielded {
            let canonical = decoded.to_string();
            if canonical != text {
                return Ok(WITHHELD.into());
            }
        }
        if scan_strings(&decoded, check)? == Verdict::Risk
            || !verify_decoded_redaction(result, &mut decoded, &redact, shielded)?
        {
            return Ok(WITHHELD.into());
        }
        if shielded {
            return Ok(decoded.to_string());
        }
    } else if shielded && text != WITHHELD {
        return download::restore(slot, text);
    }
    Ok(text)
}

struct SlotContext<'a> {
    slot: &'a str,
    prefix: &'a str,
    middle: Option<&'a str>,
    suffix: &'a str,
    quoted: &'a str,
}

impl<'a> SlotContext<'a> {
    fn new(
        raw: &'a str,
        marked: Value,
        slot: &'a str,
        quoted: &'a str,
        paired: bool,
    ) -> Result<Self, &'static str> {
        // Both ends of null differ from a quote. Marking both aliases at once
        // locates the outer quotes regardless of pointer order or matching keys.
        let marked = marked.to_string();
        let start = raw
            .bytes()
            .zip(marked.bytes())
            .position(|(a, b)| a != b)
            .ok_or("unsupported_pii_result")?;
        let tail = raw
            .bytes()
            .rev()
            .zip(marked.bytes().rev())
            .position(|(a, b)| a != b)
            .ok_or("unsupported_pii_result")?;
        let (body, suffix) = raw.split_at(raw.len() - tail);
        let (prefix, body) = body.split_at(start);
        let rest = body.strip_prefix(quoted).ok_or("unsupported_pii_result")?;
        let middle = if paired {
            Some(rest.strip_suffix(quoted).ok_or("unsupported_pii_result")?)
        } else {
            None
        };
        Ok(Self {
            slot,
            prefix,
            middle,
            suffix,
            quoted,
        })
    }

    fn render(&self, quoted: &str) -> String {
        match self.middle {
            Some(mid) => format!("{}{quoted}{mid}{quoted}{}", self.prefix, self.suffix),
            None => format!("{}{quoted}{}", self.prefix, self.suffix),
        }
    }

    fn check_retained(
        &self,
        masked: &str,
        slot_inner: &str,
        expected_quoted: &str,
    ) -> Result<(), &'static str> {
        let inner = masked
            .strip_prefix(self.prefix)
            .and_then(|s| s.strip_suffix(self.suffix))
            .ok_or("unsupported_pii_result")?;
        let Some(mid) = self.middle else {
            return Ok(());
        };
        if masked == self.render(expected_quoted) {
            return Ok(());
        }
        let delim = format!("\"{mid}\"");
        let body = inner
            .strip_prefix('"')
            .and_then(|s| s.strip_suffix('"'))
            .ok_or("unsupported_pii_result")?;
        if slot_inner.contains(&delim)
            || expected_quoted.contains(&delim)
            || !body
                .split_once(&delim)
                .is_some_and(|(_, rest)| !rest.contains(&delim))
        {
            return Err("unsupported_pii_result");
        }
        Ok(())
    }

    fn agrees(
        &self,
        candidate: Option<&str>,
        decoded: Option<&pii::ScannedText>,
        original: Option<FullRedaction>,
        minimum: Severity,
        check: &impl Fn(&str) -> Result<Verdict, &'static str>,
        redact: &impl Fn(&str) -> Result<pii::ScannedText, &'static str>,
    ) -> Result<bool, &'static str> {
        let text = candidate.unwrap_or(WITHHELD);
        let serialized_text = json!(text).to_string();
        if let Some(masked) = &original {
            let quoted_inner = self
                .quoted
                .strip_prefix('"')
                .and_then(|s| s.strip_suffix('"'))
                .ok_or("unsupported_pii_result")?;
            self.check_retained(&masked.text, quoted_inner, &serialized_text)?;
        }
        let Some(decoded) = decoded else {
            return Ok(false);
        };
        let contextual_text = format!("\"{text}\"");
        if self.quoted.len() == self.slot.len() + 2 {
            if candidate.is_none() {
                return Ok(false);
            }
            if let Some(masked) = original {
                if masked.text != self.render(&serialized_text) {
                    let quoted = redact(self.quoted)?;
                    if masked.compare_slot
                        || quoted
                            .changed_redaction(self.quoted)
                            .is_none_or(|q| masked.text != self.render(q))
                        || !decoded.covers_quoted(self.slot, &quoted)
                    {
                        return Ok(false);
                    }
                }
            }
            return Ok(true);
        }

        // Escapes can consume the first character of a match or erase a word boundary.
        let contextual = self.render(&format!("\"{}\"", self.slot));
        let report = redact(&contextual)?;
        let inconsistent =
            report.verdict(minimum) != Verdict::Risk && check(&contextual)? == Verdict::Risk;
        let full = full_redaction(&contextual, report, minimum, inconsistent)?;
        if let Some(masked) = &full {
            self.check_retained(&masked.text, self.slot, &contextual_text)?;
        }
        if candidate.is_none() {
            return Ok(false);
        }
        if let Some(masked) = original {
            // A serialized-only field rule or warning must not disappear when
            // another finding is masked. Only allow differences from escaping.
            if masked.text != self.render(&serialized_text) {
                let quoted = redact(self.quoted)?;
                if (masked.compare_slot && full.as_ref().is_none_or(|f| !f.compare_slot))
                    || quoted
                        .changed_redaction(self.quoted)
                        .is_none_or(|q| masked.text != self.render(q))
                    || !decoded.covers_quoted(self.slot, &quoted)
                {
                    return Ok(false);
                }
            }
        }
        if let Some(masked) = full {
            if masked.text != self.render(&contextual_text)
                && (masked.compare_slot
                    || !decoded.covers_contextual(
                        self.prefix,
                        self.middle,
                        self.slot,
                        &masked.report,
                    ))
            {
                return Ok(false);
            }
        }
        // A masked prefix can activate a rule only in decoded field context.
        if contextual_text != serialized_text {
            let reconstructed = self.render(&contextual_text);
            if reconstructed.len() > aw_provider::MAX_MESSAGE_BYTES
                || check(&reconstructed)? == Verdict::Risk
            {
                return Ok(false);
            }
        }
        Ok(true)
    }
}

// Check changed strings against their decoded redactions. Restore trusted
// keys in every verified leaf, including links in otherwise unchanged fields.
fn verify_decoded_redaction(
    original: &Value,
    candidate: &mut Value,
    redact: &impl Fn(&str) -> Result<pii::ScannedText, &'static str>,
    shielded: bool,
) -> Result<bool, &'static str> {
    match (original, candidate) {
        (Value::String(a), Value::String(b)) => {
            if a != b && redact(a)?.redaction() != Some(b.as_str()) {
                return Ok(false);
            }
            if shielded {
                *b = download::restore(a, std::mem::take(b))?;
            }
        }
        (Value::Array(a), Value::Array(b)) if a.len() == b.len() => {
            for (before, after) in a.iter().zip(b) {
                if !verify_decoded_redaction(before, after, redact, shielded)? {
                    return Ok(false);
                }
            }
        }
        (Value::Object(a), Value::Object(b)) if a.len() == b.len() => {
            for (key, before) in a {
                let Some(after) = b.get_mut(key) else {
                    return Ok(false);
                };
                if !verify_decoded_redaction(before, after, redact, shielded)? {
                    return Ok(false);
                }
            }
        }
        (before, after) => return Ok(before == after),
    }
    Ok(true)
}

struct ScanOutcome {
    verdict: Verdict,
    serialized_json_risk: bool,
}

fn scan_value(
    value: &Value,
    scan: &impl Fn(&str) -> Result<Verdict, &'static str>,
) -> Result<ScanOutcome, &'static str> {
    // JSON retains field context. Decoded keys and strings preserve boundaries
    // such as newlines, tabs and anchored rules.
    let serialized_json_risk = !value.is_string() && scan(&value.to_string())? == Verdict::Risk;
    let verdict = if serialized_json_risk {
        Verdict::Risk
    } else {
        scan_strings(value, scan)?
    };
    Ok(ScanOutcome {
        verdict,
        serialized_json_risk,
    })
}

fn scan_strings(
    value: &Value,
    scan: &impl Fn(&str) -> Result<Verdict, &'static str>,
) -> Result<Verdict, &'static str> {
    match value {
        Value::String(text) => return scan(text),
        Value::Array(values) => {
            for value in values {
                if scan_strings(value, scan)? == Verdict::Risk {
                    return Ok(Verdict::Risk);
                }
            }
        }
        Value::Object(values) => {
            for (key, value) in values {
                if scan(key)? == Verdict::Risk || scan_strings(value, scan)? == Verdict::Risk {
                    return Ok(Verdict::Risk);
                }
            }
        }
        _ => {}
    }
    Ok(Verdict::Pass)
}

fn replace_slot(value: &mut Value, text: &str, replacement: &Value) -> usize {
    match value {
        Value::String(s) if s == text => {
            value.clone_from(replacement);
            1
        }
        Value::Array(values) => values
            .iter_mut()
            .map(|v| replace_slot(v, text, replacement))
            .sum(),
        Value::Object(values) => values
            .values_mut()
            .map(|v| replace_slot(v, text, replacement))
            .sum(),
        _ => 0,
    }
}
