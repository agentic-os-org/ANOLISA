//! Accounting when cumulative Codex usage resumes after last-call-only events.

use agentsight_atif::{AtifTrajectory, StepSource};
use agentsight_trajectory_collector::{
    codex::{convert_codex_events, extract_private_metadata},
    scan_once, CollectorConfig, TrajectoryMaintenancePolicy, TrajectoryStore,
};
use serde_json::{json, Value};
use std::{fs, time::SystemTime};

type Usage = (u64, u64, u64);
const INITIAL: Usage = (100, 20, 40);
const LAST: Usage = (20, 4, 8);

fn count(total: Option<Usage>, last: Option<Usage>) -> Value {
    let mut info = json!({});
    for (field, usage) in [("total_token_usage", total), ("last_token_usage", last)] {
        if let Some((input, output, cached)) = usage {
            info[field] =
                json!({"input_tokens":input,"output_tokens":output,"cached_input_tokens":cached});
        }
    }
    json!({"type":"event_msg","payload":{"type":"token_count","info":info}})
}

fn user(message: &str) -> Value {
    json!({"type":"event_msg","payload":{"type":"user_message","message":message}})
}

fn assert_usage(trajectory: &AtifTrajectory, steps: &[Usage], total: Usage) {
    let usage: Vec<_> = trajectory
        .steps
        .iter()
        .filter_map(|s| s.metrics.as_ref())
        .map(|m| {
            (
                m.prompt_tokens.unwrap(),
                m.completion_tokens.unwrap(),
                m.cached_tokens.unwrap(),
            )
        })
        .collect();
    assert_eq!(usage, steps);
    let m = trajectory.final_metrics.as_ref().unwrap();
    assert_eq!(
        (
            m.total_prompt_tokens.unwrap(),
            m.total_completion_tokens.unwrap(),
            m.total_cached_tokens.unwrap()
        ),
        total
    );
}

fn check(events: &[Value], steps: &[Usage], total: Usage) -> AtifTrajectory {
    let trajectory = convert_codex_events(events, "codex").unwrap();
    assert_usage(&trajectory, steps, total);
    assert_eq!(
        extract_private_metadata(events, "codex")["assistant_message_count"],
        steps.len()
    );
    trajectory
}

#[test]
fn equal_resumed_total_keeps_the_final_user_step_in_storage() {
    let total = (120, 24, 48);
    let events = [
        json!({"type":"session_meta","payload":{"id":"resumed"}}),
        user("first"),
        count(Some(INITIAL), Some(INITIAL)),
        count(None, Some(LAST)),
        user("second"),
        count(Some(total), Some(LAST)),
    ];
    let trajectory = check(&events, &[total], total);
    assert_eq!(trajectory.steps.len(), 3);
    assert_eq!(trajectory.steps.last().unwrap().source, StepSource::User);

    let nonce = SystemTime::now()
        .duration_since(SystemTime::UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let root = std::env::temp_dir().join(format!("codex-resumed-{}-{nonce}", std::process::id()));
    let sessions = root.join(".codex/sessions");
    fs::create_dir_all(&sessions).unwrap();
    fs::write(
        sessions.join("resumed.jsonl"),
        events.iter().map(|e| format!("{e}\n")).collect::<String>(),
    )
    .unwrap();
    let store = TrajectoryStore::new_with_path(&root.join("trajectories.db")).unwrap();
    scan_once(
        &store,
        &CollectorConfig {
            scan_dirs: Some(vec![sessions]),
            scan_interval_secs: 1,
            maintenance: TrajectoryMaintenancePolicy::default(),
        },
    );
    let record = store.get("resumed").unwrap().unwrap();
    assert_eq!(record.num_steps, 3);
    assert_eq!(record.total_prompt_tokens, Some(120));
    assert_eq!(record.total_completion_tokens, Some(24));
    let saved: AtifTrajectory = serde_json::from_str(&record.atif_json).unwrap();
    assert_usage(&saved, &[total], total);
    assert_eq!(saved.steps.len(), 3);
    assert_eq!(saved.steps.last().unwrap().source, StepSource::User);
    assert_eq!(saved.extra.unwrap()["assistant_message_count"], 1);
    drop(store);
    fs::remove_dir_all(root).unwrap();
}

#[test]
fn repeated_extensions_then_resumed_advance_without_last() {
    let extended = (140, 28, 56);
    let advanced = (155, 34, 63);
    let prefix = [
        count(Some(INITIAL), Some(INITIAL)),
        count(None, Some(LAST)),
        count(None, Some(LAST)),
        user("second"),
    ];
    // A resumed advance must work both directly and after an equal snapshot.
    for equal in [None, Some(count(Some(extended), Some(LAST)))] {
        let mut events = prefix.to_vec();
        events.extend(equal);
        events.push(count(Some(advanced), None));
        check(&events, &[extended, (15, 6, 7)], advanced);
    }
}

#[test]
fn zero_last_preserves_the_baseline() {
    check(
        &[
            count(Some(INITIAL), Some(INITIAL)),
            user("second"),
            count(None, Some((0, 0, 0))),
            count(Some(INITIAL), Some(INITIAL)),
        ],
        &[INITIAL],
        INITIAL,
    );
}

#[test]
fn reset_after_extension_uses_last_and_replaces_baseline() {
    let reset = (125, 25, 47); // Only cached usage decreased from (120, 24, 48).
    check(
        &[
            count(Some(INITIAL), Some(INITIAL)),
            count(None, Some(LAST)),
            user("second"),
            count(Some(reset), Some((8, 2, 3))),
            user("third"),
            count(Some(reset), Some((8, 2, 3))),
        ],
        &[(120, 24, 48), (8, 2, 3)],
        reset,
    );
}

#[test]
fn last_only_before_first_snapshot_excludes_historical_usage_from_steps() {
    check(
        &[
            count(None, Some(LAST)),
            user("second"),
            count(Some(INITIAL), Some((10, 2, 4))),
        ],
        &[LAST, (10, 2, 4)],
        INITIAL,
    );
}
