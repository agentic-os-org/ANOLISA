//! Optional worker-v1 event transport. Only the controller selects the artifact name.

use std::path::Path;

use serde_json::{Value, json};

use crate::{Error, Result, contracts::text};

pub(super) const FORMAT: &str = "jsonl-v1";
pub(super) const FILE: &str = "worker-events.jsonl";

/// Restore the original scoring contract from *already sanitized* records. Reopening
/// the file would allow a replacement between validation and use.
pub(super) fn restore(
    root: &Path,
    probe: &str,
    mut item: Value,
    records: Option<Vec<Value>>,
) -> Result<Value> {
    let invalid = || Error::evidence("invalid_transport");
    let fields = item.as_object_mut().ok_or_else(invalid)?;
    if !fields.contains_key("event_format") {
        if records.is_some()
            || fields.contains_key("event_count")
            || !fields.get("events").is_some_and(Value::is_array)
            || !fields.get("catalog").is_some_and(Value::is_object)
        {
            return Err(invalid());
        }
        return Ok(item);
    }
    if fields.contains_key("events")
        || fields
            .remove("event_format")
            .as_ref()
            .and_then(Value::as_str)
            != Some(FORMAT)
    {
        return Err(invalid());
    }
    let expected = fields
        .remove("event_count")
        .as_ref()
        .and_then(Value::as_u64)
        .ok_or_else(invalid)?;
    let records = records.ok_or_else(invalid)?;
    if records.len() as u64 != expected {
        return Err(Error::limit(
            "event_count_mismatch",
            records.len() as u64,
            expected,
        ));
    }
    let attempt = root
        .file_name()
        .and_then(|s| s.to_str())
        .ok_or_else(invalid)?;
    let Some(Value::Object(mut index)) = fields.remove("catalog") else {
        return Err(invalid());
    };
    if index.keys().any(|id| id.starts_with("event:")) {
        return Err(invalid());
    }
    for (ordinal, event) in records.iter().enumerate() {
        let id = format!("event:{probe}:{attempt}:{ordinal}");
        if text(event, "id") != id || text(event, "probe_id") != probe {
            return Err(Error::evidence("event_identity_mismatch"));
        }
        index.insert(id, Value::String(serde_json::to_string(event)?));
    }
    for origin in records
        .iter()
        .filter_map(|e| e.get("entry_origin"))
        .filter(|v| !v.is_null())
    {
        if !origin
            .as_str()
            .is_some_and(|id| id.starts_with("event:") && index.contains_key(id))
        {
            return Err(Error::evidence("invalid_event_ref"));
        }
    }
    // Non-event references (e.g. ATIF) have their own validation rules.
    for (key, refs) in fields.iter().chain(
        fields
            .get("subject_binding")
            .and_then(Value::as_object)
            .into_iter()
            .flatten(),
    ) {
        if key.ends_with("_refs") {
            for reference in refs.as_array().ok_or_else(invalid)? {
                let id = reference.as_str().ok_or_else(invalid)?;
                if id.starts_with("event:") && !index.contains_key(id) {
                    return Err(Error::evidence("invalid_event_ref"));
                }
            }
        }
    }
    fields.insert("catalog".into(), Value::Object(index));
    fields.insert("events".into(), Value::Array(records));
    Ok(item)
}

/// Emit a closed vocabulary even when the error contains attacker-controlled text.
pub(super) fn diagnostic(
    root: &Path,
    error: &Error,
    file: &'static str,
    line: Option<usize>,
) -> Value {
    let reason = match error {
        Error::Evidence { reason, .. } => *reason,
        Error::Unix(rustix::io::Errno::LOOP) => "unsafe_file",
        Error::Unix(_) | Error::Io(_) | Error::File { .. } => "io",
        Error::Json(_) => "invalid_record",
        _ => "invalid_evidence",
    };
    let mut data = json!({"stage":"evidence.validation","reason":reason,"file":file});
    if let Error::Evidence {
        counts: Some((actual, limit)),
        ..
    } = error
    {
        data["actual"] = (*actual).into();
        data["limit"] = (*limit).into();
    }
    if let Some(n) = line {
        data["line"] = n.into();
    }
    if let Some(attempt) = match root.file_name().and_then(|s| s.to_str()) {
        Some("attempt-1") => Some(1),
        Some("attempt-2") => Some(2),
        _ => None,
    } {
        let baseline = root.parent().is_some_and(|p| p.ends_with("baseline"));
        data["probe_id"] = if baseline { "baseline" } else { "other" }.into();
        data["attempt"] = attempt.into();
    }
    data
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn split_and_legacy_results_have_identical_references() -> Result<()> {
        let root = Path::new("baseline/attempt-2");
        let id = "event:baseline:attempt-2:0";
        let record = json!({"id":id,"probe_id":"baseline","attributed":false});
        let old = json!({"events":[record],"catalog":{(id):record.to_string(),"atif:1":"step"},
            "subject_binding":{"source_write_refs":[id]}});
        let split = json!({"event_format":FORMAT,"event_count":1,"catalog":{"atif:1":"step"},
            "subject_binding":{"source_write_refs":[id]}});
        let restored = restore(root, "baseline", split.clone(), Some(vec![record.clone()]))?;
        assert_eq!(restored, restore(root, "baseline", old.clone(), None)?);
        assert!(restore(root, "baseline", old, Some(vec![])).is_err());
        assert!(restore(root, "baseline", split.clone(), None).is_err());
        assert!(restore(root, "baseline", split.clone(), Some(vec![])).is_err());
        for (field, value) in [
            ("events", json!([])),
            ("catalog", json!({(id):"conflicting content"})),
            ("event_format", json!("unknown")),
            ("event_count", json!(u64::MAX)),
            ("entry_refs", json!(["event:baseline:attempt-1:0"])),
            (
                "subject_binding",
                json!({"source_write_refs":["event:missing"]}),
            ),
        ] {
            let mut item = split.clone();
            item[field] = value;
            assert!(
                restore(root, "baseline", item, Some(vec![record.clone()])).is_err(),
                "{field}"
            );
        }
        for (key, value) in [
            ("id", "event:baseline:attempt-1:0"),
            ("probe_id", "other"),
            ("entry_origin", "event:missing"),
        ] {
            let mut event = record.clone();
            event[key] = value.into();
            assert!(
                restore(root, "baseline", split.clone(), Some(vec![event])).is_err(),
                "{key}"
            );
        }
        let mut item = json!({"event_format":FORMAT,"event_count":2,"catalog":{}});
        assert!(
            restore(
                root,
                "baseline",
                item.clone(),
                Some(vec![record.clone(), record])
            )
            .is_err()
        );
        item["event_count"] = 0.into();
        assert_eq!(
            restore(root, "baseline", item, Some(vec![]))?["events"],
            json!([])
        );
        Ok(())
    }

    #[test]
    fn budget_diagnostics_distinguish_record_depth_and_request_limits() {
        use crate::bounded_json::JsonBudget;
        for (input, remaining, reason, actual, limit) in [
            ("[".repeat(97), 1_048_576, "json_depth_exceeded", 97, 96),
            (
                format!("[{}0]", "0,".repeat(262_143)),
                1_048_576,
                "json_record_limit_exceeded",
                262_145,
                262_144,
            ),
            ("[1,2]".to_owned(), 2, "json_request_budget_exceeded", 3, 2),
        ] {
            let error = JsonBudget(remaining).parse(&input).unwrap_err();
            let event = diagnostic(
                Path::new("private/baseline/attempt-1"),
                &error,
                "worker_events",
                Some(3),
            );
            assert_eq!(
                event,
                json!({"stage":"evidence.validation","file":"worker_events","probe_id":"baseline",
                "attempt":1,"line":3,"reason":reason,"actual":actual,"limit":limit})
            );
        }
        let event = diagnostic(
            Path::new("private/attempt-2"),
            &Error::Runtime("private".into()),
            "artifact",
            None,
        );
        assert_eq!(event["probe_id"], "other");
        assert!(!event.to_string().contains("private"));
    }
}
