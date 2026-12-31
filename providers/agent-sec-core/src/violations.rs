//! Optional hints about recent process-tree denials. Only the daemon
//! can correlate the managed PID with live policy bindings.

use crate::{admitted, daemon_client, effect_fields};
use serde_json::{Map, Value};
use std::{
    fs::{self, File},
    os::unix::fs::{FileExt, MetadataExt},
    path::Path,
    time::{Duration, Instant},
};

#[cfg(test)]
mod tests;

const MAX_REASONS: usize = 3;
const MAX_REASON_BYTES: usize = 160;

pub(super) fn invoke(
    request: &Value,
    socket: &Path,
    uid: u32,
    remaining: Duration,
) -> Result<Map<String, Value>, &'static str> {
    if request["method"] != "invoke" || request["event"]["name"] != "tool.after" {
        return Err("unsupported_operation_event");
    }
    if !admitted(request, "observe") || !admitted(request, "replace_result") {
        return Err("effect_not_admitted");
    }
    let deadline = Instant::now()
        .checked_add(remaining)
        .ok_or("invalid_budget")?;
    let tool = &request["event"]["tool"];
    // Only the normalized projection carries an execution status in v1alpha2.
    // Native payloads, tool names and text cannot establish a failed call.
    let observe = || effect_fields(request, "observe", "no_diagnostic");
    if tool["result_projection"]["status"] != "error" {
        return Ok(observe());
    }
    let Some(text) =
        query(request, socket, uid, deadline).and_then(|hint| replacement(tool, &hint))
    else {
        return Ok(observe());
    };
    let mut fields = effect_fields(request, "replace_result", "recent_denial");
    fields["effects"][0]["text"] = Value::String(text);
    Ok(fields)
}

// The Adapter owns the actual write. Paired projections authorize two
// aliases of one text, never two independent blocks with different content.
fn replacement(tool: &Value, hint: &str) -> Option<String> {
    let projection = &tool["result_projection"];
    let text = projection["text"].as_str()?;
    let result = &tool["result"];
    if text.trim().is_empty() || text.len() > 16 * 1024 {
        return None;
    }
    if let Some(paths) = projection.get("text_paths") {
        let [first, second] = paths.as_array()?.as_slice() else {
            return None;
        };
        if first == second
            || result.pointer(first.as_str()?)?.as_str()? != text
            || result.pointer(second.as_str()?)?.as_str()? != text
        {
            return None;
        }
    } else if !contains_text(result, text) {
        return None;
    }
    Some(format!("{text}\n\n{hint}"))
}

fn contains_text(result: &Value, text: &str) -> bool {
    match result {
        Value::String(value) => value == text,
        Value::Array(values) => values.iter().any(|v| contains_text(v, text)),
        Value::Object(values) => values.values().any(|v| contains_text(v, text)),
        _ => false,
    }
}

fn query(request: &Value, socket: &Path, uid: u32, deadline: Instant) -> Option<String> {
    let agent = Agent::pin(&request["identity"]["instance"]["managed_target"])?;
    // Reserve time for reply framing and the outer stdio deadline.
    let deadline = deadline.checked_sub(Duration::from_millis(50))?;
    let denials = daemon_client::query_violations(socket, uid, agent.pid, deadline, |server| {
        same_view(server) && agent.current()
    })
    .ok()?;
    if denials.is_empty() || !agent.current() {
        return None;
    }
    Some(policy_hint(
        denials.into_iter().filter_map(|hit| hit.reason),
    ))
}

fn policy_hint(raw_reasons: impl Iterator<Item = String>) -> String {
    let mut reasons = Vec::new();
    for raw in raw_reasons {
        let reason = display_reason(&raw);
        if !reason.is_empty() && !reasons.contains(&reason) {
            reasons.push(reason);
            if reasons.len() == MAX_REASONS {
                break;
            }
        }
    }
    let noun = if reasons.len() > 1 { "causes" } else { "cause" };
    let detail = if reasons.is_empty() {
        "\n- An operation was recently denied in this process tree.".to_owned()
    } else {
        format!(
            " (recent denials in this process tree)\n- {}",
            reasons.join("\n- ")
        )
    };
    format!("[AgentSecCore] Possible policy-related {noun} of this failure{detail}")
}

// Keep each reason on one line. Paths and other details in the reason
// are visible to the model and user even when resource is null.
fn display_reason(raw: &str) -> String {
    let line = raw.replace(
        |c: char| c.is_control() || matches!(c, '\u{2028}' | '\u{2029}'),
        " ",
    );
    let text = line.trim();
    if text.len() <= MAX_REASON_BYTES {
        return text.to_owned();
    }
    let end = text.floor_char_boundary(MAX_REASON_BYTES - '…'.len_utf8());
    format!("{}…", &text[..end])
}

// A socket in an ancestor namespace has no visible peer PID. A peer in
// a child namespace has an additional NSpid entry in our procfs view.
fn same_view(pid: u32) -> bool {
    let Ok(status) = fs::read(format!("/proc/{pid}/status")) else {
        return false;
    };
    status.split(|&b| b == b'\n').any(|line| {
        line.strip_prefix(b"NSpid:")
            .is_some_and(|ids| ids.trim_ascii() == pid.to_string().as_bytes())
    })
}

struct Agent<'a> {
    pid: u32,
    ticks: u64,
    namespace: &'a str,
    stat: File,
}

impl<'a> Agent<'a> {
    fn pin(target: &'a Value) -> Option<Self> {
        let process = &target["reference"];
        if target["kind"] != "linux_process"
            || !matches!(
                target["provenance"].as_str()?,
                "platform_confirmed" | "peer_verified"
            )
            || process["boot_id"]
                != fs::read_to_string("/proc/sys/kernel/random/boot_id")
                    .ok()?
                    .trim()
            || !same_view(std::process::id())
        {
            return None;
        }
        let pid = u32::try_from(process["pid"].as_u64()?).ok()?;
        let agent = Self {
            pid,
            ticks: process["start_ticks"].as_u64()?,
            namespace: process["pid_namespace"].as_str()?,
            stat: File::open(format!("/proc/{pid}/stat")).ok()?,
        };
        agent.current().then_some(agent)
    }

    fn current(&self) -> bool {
        self.check().is_some()
    }

    fn check(&self) -> Option<()> {
        let dir = format!("/proc/{}", self.pid);
        let ns = Path::new(self.namespace);
        let root = fs::metadata(format!("{dir}/root")).ok()?;
        let ours = fs::metadata("/").ok()?;
        if fs::read_link("/proc/self/ns/pid").ok()? != ns
            || fs::read_link(format!("{dir}/ns/pid")).ok()? != ns
            || fs::read_link(format!("{dir}/ns/mnt")).ok()?
                != fs::read_link("/proc/self/ns/mnt").ok()?
            || (root.dev(), root.ino()) != (ours.dev(), ours.ino())
        {
            return None;
        }
        // A held procfs handle cannot retarget a recycled PID. The comm
        // field can contain ')' and non-UTF-8 bytes.
        let mut buf = [0; 4096];
        let size = self.stat.read_at(&mut buf, 0).ok()?;
        let fields = buf[..size].rsplit(|&b| b == b')').next()?;
        let mut fields = std::str::from_utf8(fields).ok()?.split_ascii_whitespace();
        if matches!(fields.next()?, "Z" | "X" | "x") {
            return None;
        }
        (fields.nth(18)?.parse::<u64>().ok()? == self.ticks).then_some(())
    }
}
