//! V1 matching priorities over candidates already restricted to the observation owner.

use asc_security_events::timestamp::{stored_order_key, stored_timestamp_micros};
use asc_security_events::{CorrelationCandidate, SecurityEvent, extract_verdict};
use serde_json::{Value, json};
use sha2::{Digest, Sha256};

use super::{QueryControl, QueryError, QueryObservation};

use super::ZERO_RUN_ID;

pub(super) fn correlate(
    record: &QueryObservation,
    candidates: &[CorrelationCandidate],
    control: &QueryControl,
) -> Result<Vec<Value>, QueryError> {
    if record.session_id.trim().is_empty() {
        return Ok(Vec::new());
    }
    let categories: &[&str] = match record.hook.as_str() {
        "before_tool_call" => &["code_scan", "skill_ledger", "pii_scan"],
        "before_agent_run" => &["prompt_scan", "pii_scan"],
        "after_tool_call" => &["pii_scan"],
        _ => return Ok(Vec::new()),
    };
    let real_run = !record.run_id.trim().is_empty() && record.run_id != ZERO_RUN_ID;
    let exact = real_run
        && record
            .tool_call_id
            .as_deref()
            .is_some_and(|v| !v.trim().is_empty());
    let run_match = real_run && record.hook == "before_agent_run";
    let reason = if exact {
        "tool_call_id"
    } else if run_match {
        "run_id"
    } else {
        "field+time"
    };
    let items = categories
        .iter()
        .filter_map(|category| {
            let selected = candidates
                .iter()
                .take_while(|_| !control.is_cancelled())
                .filter_map(|candidate| {
                    let event = &candidate.event;
                    if Some(event.uid) != record.uid
                        || event.category != *category
                        || event.session_id.as_deref() != Some(record.session_id.as_str())
                        || (real_run && event.run_id.as_deref() != Some(record.run_id.as_str()))
                        || (exact && event.tool_call_id != record.tool_call_id)
                    {
                        return None;
                    }
                    // Ordering-only epoch/rank cannot express a duration: the
                    // shared leap bucket compresses a whole second. Compare
                    // chronological microsecond instants instead.
                    let delta_micros =
                        event_instant_micros(candidate) - observation_instant_micros(record);
                    let rank = if exact || run_match {
                        exact_rank(record, event)
                    } else if delta_micros.abs() <= 10_000_000 {
                        field_rank(record, event)
                    } else {
                        None
                    }?;
                    Some((candidate, rank, delta_micros))
                })
                .min_by(|(a, ar, ad), (b, br, bd)| {
                    let (ae, ak) = event_order_key(a);
                    let (be, bk) = event_order_key(b);
                    ar.cmp(br)
                        .then_with(|| ad.abs().cmp(&bd.abs()))
                        .then_with(|| ae.total_cmp(&be))
                        .then_with(|| ak.cmp(&bk))
                        .then_with(|| a.event.event_id.cmp(&b.event.event_id))
                });
            selected.map(|(candidate, rank, delta_micros)| {
                let mut event = json!(candidate.event);
                if let Some(verdict) = extract_verdict(&candidate.event.details) {
                    event["verdict"] = json!(verdict);
                }
                if candidate.event.category == "skill_ledger" {
                    project_skill(&mut event);
                }
                #[allow(clippy::cast_precision_loss)] // Bounded query window, exact sub-second.
                let delta = delta_micros as f64 / 1_000_000.0;
                json!({"kind":"security", "uid":record.uid,
                "observability_event_id":record.id, "observability":record,
                "hook":record.hook, "session_id":record.session_id, "run_id":record.run_id,
                "call_id":record.call_id, "tool_call_id":record.tool_call_id,
                "timestamp":candidate.event.timestamp, "timestamp_epoch":candidate.timestamp_epoch,
                "event":event, "match":{"reason":reason, "rank":rank, "time_delta_seconds":delta}})
            })
        })
        .collect();
    control.check()?;
    Ok(items)
}

/// Chronological instant of the observation in POSIX microseconds.
///
/// Ordinary rows keep the stored epoch, which is exactly v1's duration basis.
/// A leap row's epoch is an ordering bucket, so its instant comes from the
/// authoritative text instead; the text is the only place the leap fraction
/// survives.
fn observation_instant_micros(record: &QueryObservation) -> i64 {
    leap_or_epoch_micros(&record.timestamp, record.timestamp_epoch)
}

/// Chronological instant of the candidate in POSIX microseconds.
fn event_instant_micros(candidate: &CorrelationCandidate) -> i64 {
    leap_or_epoch_micros(&candidate.event.timestamp, candidate.timestamp_epoch)
}

/// Stored ordering key for selecting between candidates of equal duration.
///
/// The shared bucket compresses different instants onto one projected
/// microsecond (a leap fraction and the following second's same fraction, and
/// a whole leap with midnight). The contract orders those ties by the
/// authoritative text's `(bucket epoch, rank)` rather than by event id.
fn event_order_key(candidate: &CorrelationCandidate) -> (f64, i64) {
    stored_order_key(&candidate.event.timestamp, "timestamp")
        .unwrap_or((candidate.timestamp_epoch, 0))
}

fn leap_or_epoch_micros(text: &str, epoch: f64) -> i64 {
    if text.len() >= 19
        && &text[17..19] == "60"
        && let Ok(micros) = stored_timestamp_micros(text, "timestamp")
    {
        return micros;
    }
    #[allow(clippy::cast_possible_truncation)]
    let micros = (epoch * 1_000_000.0).round() as i64;
    micros
}

fn project_skill(event: &mut Value) {
    let result = &event["details"]["result"];
    let request = &event["details"]["request"];
    let command = [&result["command"], &request["command"]]
        .into_iter()
        .filter_map(Value::as_str)
        .find(|s| !s.is_empty())
        .map(str::to_owned);
    let name = if result["results"].is_array() {
        None
    } else {
        result["skill_name"]
            .as_str()
            .filter(|s| !s.is_empty())
            .map(str::to_owned)
            .or_else(|| {
                request["skill_dir"]
                    .as_str()
                    .and_then(|path| std::path::Path::new(path).file_name())
                    .and_then(|name| name.to_str())
                    .map(str::to_owned)
            })
    };
    if let Some(command) = command {
        event["command"] = json!(command);
    }
    if let Some(name) = name {
        event["skill_name"] = json!(name);
    }
}

fn exact_rank(record: &QueryObservation, event: &SecurityEvent) -> Option<u8> {
    if event.category != "pii_scan" {
        return Some(0);
    }
    let expected = match record.hook.as_str() {
        "before_tool_call" => "tool_input",
        "after_tool_call" => "tool_output",
        _ => return Some(0),
    };
    let request = event.details.get("request")?.as_object()?;
    if let Some(source) = request
        .get("source")
        .and_then(Value::as_str)
        .filter(|s| !s.trim().is_empty())
    {
        return (source == expected).then_some(0);
    }
    hash_rank(record, event)
}

fn values<'a>(value: &'a Value, keys: &[&str]) -> Vec<&'a str> {
    keys.iter()
        .filter_map(|key| value.get(key).and_then(Value::as_str))
        .filter(|v| !v.trim().is_empty())
        .collect()
}

fn observation_values(record: &QueryObservation, category: &str) -> Vec<String> {
    let values = if category == "prompt_scan" {
        values(&record.metrics, &["prompt", "user_input", "text", "input"])
    } else if record.hook == "before_agent_run" {
        values(
            &record.metrics,
            &[
                "pii_scan_input_sha256",
                "prompt",
                "user_input",
                "text",
                "input",
            ],
        )
    } else if category == "pii_scan" {
        values(&record.metrics, &["pii_scan_input_sha256"])
    } else if record.hook == "before_tool_call" && category == "code_scan" {
        match &record.metrics["parameters"] {
            Value::String(s) if !s.trim().is_empty() => vec![s.as_str()],
            v => values(v, &["command", "cmd", "code", "script", "input"]),
        }
    } else {
        Vec::new()
    };
    values.into_iter().map(str::to_owned).collect()
}

fn hash_rank(record: &QueryObservation, event: &SecurityEvent) -> Option<u8> {
    let hash = event.details.get("request")?.get("text_sha256")?.as_str()?;
    if event.category == "prompt_scan" {
        // Only older observations need a fallback from potentially redacted text.
        if let Some(input) = record.metrics["prompt_scan_input_sha256"].as_str() {
            return (input == hash).then_some(0);
        }
        return observation_values(record, "prompt_scan")
            .iter()
            .any(|text| format!("{:x}", Sha256::digest(text.trim().as_bytes())) == hash)
            .then_some(0);
    }
    observation_values(record, "pii_scan")
        .iter()
        .any(|value| {
            (value.len() == 64
                && value
                    .bytes()
                    .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
                && value == hash)
                || format!("{:x}", Sha256::digest(value.as_bytes())) == hash
        })
        .then_some(0)
}

fn field_rank(record: &QueryObservation, event: &SecurityEvent) -> Option<u8> {
    if event.category == "skill_ledger" {
        return None;
    }
    if event.category == "pii_scan"
        || (event.category == "prompt_scan"
            && event.details.get("request")?.get("text_sha256").is_some())
    {
        return hash_rank(record, event);
    }
    let request = event.details.get("request")?;
    let keys: &[&str] = match event.category.as_str() {
        "prompt_scan" => &["text", "prompt", "user_input", "input"],
        "code_scan" => &["code", "command", "cmd", "script"],
        _ => return None,
    };
    let event_values = values(request, keys);
    observation_values(record, &event.category)
        .iter()
        .flat_map(|a| event_values.iter().filter_map(move |b| string_rank(a, b)))
        .min()
}

fn string_rank(a: &str, b: &str) -> Option<u8> {
    let a = a.split_whitespace().collect::<Vec<_>>().join(" ");
    let b = b.split_whitespace().collect::<Vec<_>>().join(" ");
    if a.is_empty() || b.is_empty() {
        None
    } else if a == b {
        Some(0)
    } else if a.ends_with(&b) || b.ends_with(&a) {
        Some(1)
    } else if a.starts_with(&b) || b.starts_with(&a) {
        Some(2)
    } else {
        None
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn with_defaults(defaults: &Value, fields: &Value) -> Value {
        let mut object = defaults.as_object().unwrap().clone();
        object.extend(fields.as_object().unwrap().clone());
        Value::Object(object)
    }

    /// QRY-008: executable query-contract coverage.
    #[test]
    fn frozen_v1_single_and_batch_matches_agree_with_core() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../../../../fixtures/query/v1-correlation.json"
        ))
        .unwrap();
        for case in fixture["cases"].as_array().unwrap() {
            let record: QueryObservation =
                serde_json::from_value(with_defaults(&fixture["record_defaults"], &case["record"]))
                    .unwrap();
            let mut candidates: Vec<CorrelationCandidate> = case["candidates"]
                .as_array()
                .unwrap()
                .iter()
                .map(|row| CorrelationCandidate {
                    event: serde_json::from_value(with_defaults(
                        &fixture["event_defaults"],
                        &row["event"],
                    ))
                    .unwrap(),
                    timestamp_epoch: row["timestamp_epoch"].as_f64().unwrap(),
                })
                .collect();
            // Even an incorrectly broad adapter result cannot cross ownership during matching.
            let mut foreign = candidates.clone();
            for candidate in &mut foreign {
                candidate.event.uid = 2000;
            }
            candidates.extend(foreign);
            let actual: Vec<Value> = correlate(&record,&candidates,&QueryControl::new(std::time::Instant::now()+std::time::Duration::from_secs(5), || false)).unwrap().iter().map(|item| json!({
                "event_id":item["event"]["event_id"], "reason":item["match"]["reason"],
                "rank":item["match"]["rank"], "time_delta_seconds":item["match"]["time_delta_seconds"]
            })).collect();
            assert_eq!(json!(actual), case["expected"], "{}", case["name"]);
        }
    }

    #[test]
    fn zero_run_prompt_and_pii_use_distinct_scan_inputs() {
        let timestamp = "2026-01-01T00:00:00Z";
        let mut record = timed_record(timestamp, 0.0);
        record.hook = "before_agent_run".into();
        record.run_id = ZERO_RUN_ID.into();
        let prompt = " \t联系  alice@example.com\r\n";
        let original = format!("{:x}", Sha256::digest(prompt.as_bytes()));
        let trimmed = format!("{:x}", Sha256::digest(prompt.trim().as_bytes()));
        let candidates = [
            ("wrong-prompt", "prompt_scan", &original, 0.0),
            ("wrong-pii", "pii_scan", &trimmed, 0.0),
            ("prompt", "prompt_scan", &trimmed, 0.5),
            ("pii", "pii_scan", &original, 0.5),
        ]
        .map(|(id, category, digest, epoch)| {
            let mut candidate = timed_candidate(id, timestamp, epoch);
            candidate.event.category = category.into();
            candidate
                .event
                .details
                .insert("request".into(), json!({"text_sha256": digest}));
            candidate
        });
        for metrics in [
            json!({"prompt": prompt, "pii_scan_input_sha256": original}),
            json!({"prompt": "[REDACTED]", "prompt_scan_input_sha256": trimmed,
                   "pii_scan_input_sha256": original}),
        ] {
            record.metrics = metrics;
            let control = QueryControl::new(
                std::time::Instant::now() + std::time::Duration::from_secs(5),
                || false,
            );
            let matches = correlate(&record, &candidates, &control).unwrap();
            assert_eq!(matches.len(), 2);
            assert_eq!(matches[0]["event"]["event_id"], "prompt");
            assert_eq!(matches[0]["match"]["reason"], "field+time");
            assert_eq!(matches[1]["event"]["event_id"], "pii");
        }
    }

    #[test]
    fn prompt_hash_correlates_without_storing_input() {
        let mut record = timed_record("2026-01-01T00:00:00Z", 0.0);
        record.hook = "before_agent_run".into();
        record.metrics = json!({"prompt": "hello"});
        let mut event = timed_candidate("id", "2026-01-01T00:00:00Z", 0.0).event;
        event.category = "prompt_scan".into();
        event.details.insert(
            "request".into(),
            json!({
                "text_sha256": format!("{:x}", Sha256::digest(b"hello"))
            }),
        );
        assert_eq!(field_rank(&record, &event), Some(0));
        record.metrics = json!({"prompt": "other"});
        assert_eq!(field_rank(&record, &event), None);
    }

    fn timed_record(timestamp: &str, epoch: f64) -> QueryObservation {
        serde_json::from_value(json!({
            "id": 1,
            "uid": 1000,
            "hook": "before_tool_call",
            "timestamp": timestamp,
            "timestamp_epoch": epoch,
            "session_id": "s",
            "run_id": "",
            "call_id": null,
            "tool_call_id": null,
            "metadata": {},
            "metrics": {"parameters": {"command": "echo x"}}
        }))
        .unwrap()
    }

    fn timed_candidate(id: &str, timestamp: &str, epoch: f64) -> CorrelationCandidate {
        CorrelationCandidate {
            event: serde_json::from_value(json!({
                "event_id": id,
                "category": "code_scan",
                "event_type": "scan",
                "result": "succeeded",
                "timestamp": timestamp,
                "uid": 1000,
                "pid": 1,
                "trace_id": "",
                "session_id": "s",
                "run_id": "",
                "call_id": null,
                "tool_call_id": null,
                "details": {"request": {"code": "echo x"}}
            }))
            .unwrap(),
            timestamp_epoch: epoch,
        }
    }

    fn selected_id(record: &QueryObservation, candidates: &[CorrelationCandidate]) -> String {
        let items = correlate(
            record,
            candidates,
            &QueryControl::new(
                std::time::Instant::now() + std::time::Duration::from_secs(5),
                || false,
            ),
        )
        .unwrap();
        items[0]["event"]["event_id"].as_str().unwrap().to_owned()
    }

    /// A leap fraction and the following midnight fraction project onto one
    /// POSIX microsecond; the stored order key, not the event id, breaks it.
    #[test]
    fn equal_duration_candidates_follow_the_stored_order_key() {
        let record = timed_record("2016-12-31T23:59:60.500000Z", 1_483_228_799.999_999);
        let candidates = [
            timed_candidate("a-midnight", "2017-01-01T00:00:00.500000Z", 1_483_228_800.5),
            timed_candidate(
                "z-leap",
                "2016-12-31T23:59:60.500000Z",
                1_483_228_799.999_999,
            ),
        ];
        assert_eq!(
            selected_id(&record, &candidates),
            "z-leap",
            "the shared projected instant is ordered by bucket epoch, then rank"
        );
    }

    /// Ordinary fractional seconds subtract as integer microseconds.
    #[test]
    fn ordinary_fractional_durations_are_microsecond_exact() {
        let record = timed_record("2030-01-01T00:00:00.250000Z", 1_893_456_000.25);
        let candidates = [timed_candidate(
            "next-quarter",
            "2030-01-01T00:00:00.500000Z",
            1_893_456_000.5,
        )];
        let items = correlate(
            &record,
            &candidates,
            &QueryControl::new(
                std::time::Instant::now() + std::time::Duration::from_secs(5),
                || false,
            ),
        )
        .unwrap();
        let delta = items[0]["match"]["time_delta_seconds"].as_f64().unwrap();
        assert!((delta - 0.25).abs() < 1e-9, "got {delta}");
    }
}
