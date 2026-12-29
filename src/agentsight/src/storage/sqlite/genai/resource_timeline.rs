//! Session resource timeline queries and activity phase derivation.

use std::collections::HashSet;

use rusqlite::params;
use serde::Serialize;

use super::GenAISqliteStore;
use super::resource::ResourceSample;

/// One classified interval on a Session resource timeline.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct SessionPhase {
    /// `llm`, `tool_call`, or `idle`.
    pub kind: String,
    /// Inclusive interval start in Unix epoch nanoseconds.
    pub start_timestamp_ns: i64,
    /// Inclusive interval end in Unix epoch nanoseconds.
    pub end_timestamp_ns: i64,
    /// Provider tool-call identifier for inferred Tool Call intervals.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub tool_call_id: Option<String>,
}

/// Raw process samples and derived LLM/Tool Call intervals for one Session.
#[derive(Debug, Clone, Serialize, PartialEq)]
pub struct SessionResourceTimeline {
    /// Session whose calls determine the time range and associated PIDs.
    pub session_id: String,
    /// Process-level observations in ascending timestamp order.
    pub samples: Vec<ResourceSample>,
    /// LLM and inferred Tool Call intervals clipped to the requested range.
    pub phases: Vec<SessionPhase>,
}

#[derive(Debug)]
struct SessionCall {
    start_ns: i64,
    end_ns: i64,
    pid: i32,
    tool_call_ids: Vec<String>,
    tool_response_ids: HashSet<String>,
}

impl GenAISqliteStore {
    /// Returns process samples and derived activity intervals for a Session.
    pub fn get_session_resource_timeline(
        &self,
        session_id: &str,
        start_ns: Option<i64>,
        end_ns: Option<i64>,
        max_points: usize,
    ) -> Result<Option<SessionResourceTimeline>, Box<dyn std::error::Error>> {
        let conn = self
            .conn
            .lock()
            .map_err(|error| format!("GenAI SQLite connection mutex poisoned: {error}"))?;
        let mut statement = conn.prepare(
            "SELECT start_timestamp_ns,
                    COALESCE(end_timestamp_ns, start_timestamp_ns),
                    COALESCE(pid, 0) AS pid, tool_call_ids, input_messages
             FROM genai_events
             WHERE event_type = 'llm_call' AND session_id = ?1
             ORDER BY start_timestamp_ns ASC",
        )?;
        let rows = statement.query_map(params![session_id], |row| {
            let tool_ids_json: Option<String> = row.get(3)?;
            let input_messages_json: Option<String> = row.get(4)?;
            Ok(SessionCall {
                start_ns: row.get(0)?,
                end_ns: row.get(1)?,
                // `pid` is nullable in the schema; a NULL (only producible by
                // a foreign writer) falls back to 0, which matches no
                // samples, instead of failing the whole timeline query.
                pid: row.get::<_, i64>(2)? as i32,
                tool_call_ids: parse_string_array(tool_ids_json.as_deref()),
                tool_response_ids: parse_tool_response_ids(input_messages_json.as_deref()),
            })
        })?;
        let calls: Vec<SessionCall> = rows.collect::<Result<_, _>>()?;
        if calls.is_empty() {
            return Ok(None);
        }

        let default_start = calls.first().map(|call| call.start_ns).unwrap_or(0);
        let default_end = calls
            .iter()
            .map(|call| call.end_ns.max(call.start_ns))
            .max()
            .unwrap_or(default_start);
        let range_start = start_ns.unwrap_or(default_start).max(0);
        let range_end = end_ns.unwrap_or(default_end).max(range_start);
        let pids: Vec<i32> = calls
            .iter()
            .map(|call| call.pid)
            .collect::<HashSet<_>>()
            .into_iter()
            .collect();

        let samples = query_samples(&conn, &pids, range_start, range_end, max_points)?;
        let phases = derive_phases(&calls, range_start, range_end);
        Ok(Some(SessionResourceTimeline {
            session_id: session_id.to_string(),
            samples,
            phases,
        }))
    }
}

fn query_samples(
    conn: &rusqlite::Connection,
    pids: &[i32],
    start_ns: i64,
    end_ns: i64,
    max_points: usize,
) -> Result<Vec<ResourceSample>, rusqlite::Error> {
    use rusqlite::types::Value;
    if pids.is_empty() {
        return Ok(Vec::new());
    }
    let placeholders = (1..=pids.len())
        .map(|index| format!("?{index}"))
        .collect::<Vec<_>>()
        .join(",");
    let start_index = pids.len() + 1;
    let end_index = pids.len() + 2;
    let sample_index = pids.len() + 3;
    let limit_index = pids.len() + 4;
    let filter =
        format!("pid IN ({placeholders}) AND timestamp_ns BETWEEN ?{start_index} AND ?{end_index}");
    let mut values: Vec<Value> = pids
        .iter()
        .map(|pid| Value::Integer(i64::from(*pid)))
        .collect();
    values.push(Value::Integer(start_ns));
    values.push(Value::Integer(end_ns));
    // Read both the group widths and the selected observations from one snapshot.
    let snapshot = (pids.len() > 1 && conn.is_autocommit())
        .then(|| conn.unchecked_transaction())
        .transpose()?;
    let total: usize = conn.query_row(
        &format!("SELECT COUNT(*) FROM agent_resource_samples WHERE {filter}"),
        rusqlite::params_from_iter(&values),
        |row| row.get(0),
    )?;
    let max_points = max_points.max(1);
    let sql = if total > max_points && pids.len() > 1 {
        // The dashboard averages readings per PID and sums them by nearest second.
        let mut buckets = conn.prepare(&format!(
            "SELECT CAST(ROUND(timestamp_ns / 1e9) AS INTEGER) AS second, COUNT(*)
             FROM agent_resource_samples WHERE {filter} GROUP BY second ORDER BY second"
        ))?;
        let mut sample = |count: usize| {
            sample_seconds(
                buckets.query(rusqlite::params_from_iter(&values))?,
                count.max(max_points),
                max_points,
            )
        };
        let (mut seconds, eligible) = sample(total)?;
        if eligible > 0 && eligible < total {
            // With a very small cap some buckets cannot fit at all.
            // Recalculate the spacing over only the rows that can be shown.
            seconds = sample(eligible)?.0;
        }
        let json = serde_json::to_string(&seconds)
            .map_err(|e| rusqlite::Error::ToSqlConversionFailure(Box::new(e)))?;
        values.push(Value::Text(json));
        format!(
            "SELECT timestamp_ns, pid, agent_name, cpu_percent, memory_bytes
             FROM agent_resource_samples
             WHERE {filter} AND ROUND(timestamp_ns / 1e9) IN (SELECT value FROM json_each(?{sample_index}))
             ORDER BY timestamp_ns ASC, pid ASC
             LIMIT ?{limit_index}"
        )
    } else {
        let stride = total.max(1).div_ceil(max_points);
        values.push(Value::Integer(stride as i64));
        format!(
            "SELECT timestamp_ns, pid, agent_name, cpu_percent, memory_bytes
             FROM (
                 SELECT timestamp_ns, pid, agent_name, cpu_percent, memory_bytes,
                        ROW_NUMBER() OVER (ORDER BY timestamp_ns ASC, pid ASC) AS row_num
                 FROM agent_resource_samples
                 WHERE {filter}
             )
             WHERE (row_num - 1) % ?{sample_index} = 0
             ORDER BY timestamp_ns ASC, pid ASC
             LIMIT ?{limit_index}"
        )
    };
    values.push(Value::Integer(max_points as i64));
    let mut statement = conn.prepare(&sql)?;
    let rows = statement.query_map(rusqlite::params_from_iter(values), |row| {
        Ok(ResourceSample {
            timestamp_ns: row.get(0)?,
            pid: row.get(1)?,
            agent_name: row.get(2)?,
            cpu_percent: row.get(3)?,
            memory_bytes: row.get(4)?,
        })
    })?;
    let samples = rows.collect::<Result<_, _>>()?;
    drop(statement);
    if let Some(tx) = snapshot {
        tx.commit()?;
    }
    Ok(samples)
}

fn sample_seconds(
    mut rows: rusqlite::Rows<'_>,
    total: usize,
    budget: usize,
) -> rusqlite::Result<(Vec<i64>, usize)> {
    #[derive(Default)]
    struct SamplingState {
        credit: usize,
        offset: usize,
        pending: Option<i64>,
    }
    let interval = total.div_ceil(budget);
    // One candidate per observed bucket width, independent of session duration.
    let mut by_width = std::collections::BTreeMap::<usize, SamplingState>::new();
    let mut first = None;
    let mut selected = Vec::new();
    let mut eligible = 0;
    let mut remaining = budget;
    while let Some(row) = rows.next()? {
        let second: i64 = row.get(0)?;
        let width: usize = row.get(1)?;
        first.get_or_insert(second);
        if width > budget {
            continue;
        }
        eligible += width;
        // For each width keep floor(n * budget / total) of its n buckets.
        // A stream of raw values cannot crowd out simultaneous minute rollups.
        let state = by_width.entry(width).or_default();
        // Rotate through a sampling interval to avoid repeatedly choosing
        // the same PID when equal-width groups alternate membership.
        if state.pending.is_none() || state.credit / budget == state.offset {
            state.pending = Some(second);
        }
        state.credit += budget;
        if state.credit >= total {
            selected.extend(state.pending.take());
            remaining -= width;
            state.credit -= total;
            state.offset = (state.offset + 1) % interval;
        }
    }

    // Spend spare rows on complete buckets, preferring wider ones.
    for (width, state) in by_width.into_iter().rev() {
        if width <= remaining
            && let Some(second) = state.pending
        {
            selected.push(second);
            remaining -= width;
        }
    }
    if selected.is_empty() {
        // No complete bucket fits. The outer LIMIT bounds the first one.
        selected.extend(first);
    }
    Ok((selected, eligible))
}

fn derive_phases(calls: &[SessionCall], range_start: i64, range_end: i64) -> Vec<SessionPhase> {
    let mut phases = Vec::new();
    for (index, call) in calls.iter().enumerate() {
        push_clipped_phase(
            &mut phases,
            "llm",
            call.start_ns,
            call.end_ns,
            None,
            range_start,
            range_end,
        );
        for tool_call_id in &call.tool_call_ids {
            let Some(tool_end) = calls[index + 1..]
                .iter()
                .find(|next| next.tool_response_ids.contains(tool_call_id))
                .map(|next| next.start_ns)
            else {
                continue;
            };
            push_clipped_phase(
                &mut phases,
                "tool_call",
                call.end_ns,
                tool_end,
                Some(tool_call_id.clone()),
                range_start,
                range_end,
            );
        }
    }
    phases.sort_by_key(|phase| phase.start_timestamp_ns);
    let mut idle_phases = Vec::new();
    let mut occupied_until = range_start;
    for phase in &phases {
        if phase.start_timestamp_ns > occupied_until {
            push_clipped_phase(
                &mut idle_phases,
                "idle",
                occupied_until,
                phase.start_timestamp_ns,
                None,
                range_start,
                range_end,
            );
        }
        occupied_until = occupied_until.max(phase.end_timestamp_ns);
    }
    if occupied_until < range_end {
        push_clipped_phase(
            &mut idle_phases,
            "idle",
            occupied_until,
            range_end,
            None,
            range_start,
            range_end,
        );
    }
    phases.extend(idle_phases);
    phases.sort_by_key(|phase| phase.start_timestamp_ns);
    phases
}

fn push_clipped_phase(
    phases: &mut Vec<SessionPhase>,
    kind: &str,
    start_ns: i64,
    end_ns: i64,
    tool_call_id: Option<String>,
    range_start: i64,
    range_end: i64,
) {
    let start = start_ns.max(range_start);
    let end = end_ns.min(range_end).max(start);
    if end > start {
        phases.push(SessionPhase {
            kind: kind.to_string(),
            start_timestamp_ns: start,
            end_timestamp_ns: end,
            tool_call_id,
        });
    }
}

fn parse_string_array(value: Option<&str>) -> Vec<String> {
    value
        .and_then(|json| serde_json::from_str::<Vec<String>>(json).ok())
        .unwrap_or_default()
}

fn parse_tool_response_ids(value: Option<&str>) -> HashSet<String> {
    let Some(json) = value else {
        return HashSet::new();
    };
    let Ok(messages) = serde_json::from_str::<serde_json::Value>(json) else {
        return HashSet::new();
    };
    let mut ids = HashSet::new();
    // Crash-drain records can retain the request envelope. Its tools and
    // other metadata are not conversation evidence.
    if messages.is_object()
        && (messages.get("messages").is_some() || messages.get("input").is_some())
    {
        for key in ["messages", "input"] {
            if let Some(items) = messages.get(key).filter(|value| value.is_array()) {
                collect_tool_response_ids(items, &mut ids);
            }
        }
    } else {
        collect_tool_response_ids(&messages, &mut ids);
    }
    ids
}

fn collect_tool_response_ids(value: &serde_json::Value, ids: &mut HashSet<String>) {
    match value {
        serde_json::Value::Array(values) => {
            for value in values {
                collect_tool_response_ids(value, ids);
            }
        }
        serde_json::Value::Object(object) => {
            let kind = object.get("type").and_then(serde_json::Value::as_str);
            let role = object.get("role").and_then(serde_json::Value::as_str);
            let id_key = match kind {
                Some("tool_call_response") => Some("id"),
                Some("tool_result") => Some("tool_use_id"),
                Some("function_call_output") => Some("call_id"),
                _ if role == Some("tool") && object.contains_key("tool_call_id") => {
                    Some("tool_call_id")
                }
                _ => None,
            };
            if let Some(key) = id_key {
                if let Some(id) = object.get(key).and_then(serde_json::Value::as_str) {
                    ids.insert(id.to_string());
                }
                // Result payloads may themselves contain response-shaped JSON.
                return;
            }
            if kind.is_some_and(|kind| kind != "message") || role.is_none() {
                return;
            }
            // Only message containers hold protocol blocks. In particular,
            // tool arguments and schemas must not manufacture completions.
            for key in ["parts", "content"] {
                if let Some(items) = object.get(key).filter(|value| value.is_array()) {
                    collect_tool_response_ids(items, ids);
                }
            }
        }
        _ => {}
    }
}

#[cfg(test)]
#[path = "resource_timeline_tests.rs"]
mod tests;
