//! Exercise sampler buffering and transaction visibility through a second SQLite connection.

use super::batch::MAX_PENDING_ROWS;
use super::*;
use serde_json::json;

fn point(timestamp_ns: i64, generation: u64, rate: u64) -> Observation {
    (
        ResourceSample {
            timestamp_ns,
            pid: 42,
            agent_name: Some("test".into()),
            cpu_percent: 1.0,
            memory_bytes: 1024,
        },
        ResourceDetails {
            rollup: None,
            process_start_ticks: generation,
            write_bps: Some(rate),
            finding: None,
        },
    )
}

#[test]
fn ordinary_points_keep_their_rates_and_generations_until_the_deadline() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("genai_events.db");
    let store = GenAISqliteStore::new_with_path(&path, Default::default()).unwrap();
    let reader = GenAISqliteStore::open_read_only_existing(&path).unwrap();
    let mut batch = ResourceBatch::new();
    let start = batch.last_flush;
    batch
        .rows
        .extend([point(1, 7, 10), point(2, 7, 30), point(4, 8, 20)]);
    assert!(!batch.due(start + Duration::from_secs(4)));
    assert!(reader.resource_trend(42, 7, 0, 10).unwrap().is_empty());
    // The deadline must fire even if no process remains on the fifth tick.
    assert!(batch.due(start + Duration::from_secs(5)));
    batch.flush(&store, |_, _| panic!("unexpected diagnosis"));
    assert!(!batch.due(start + Duration::from_secs(60)));
    let old = reader.resource_trend(42, 7, 0, 10).unwrap();
    assert_eq!(old.len(), 2);
    assert_eq!(old[0]["write_bps"], 10);
    assert_eq!(old[1]["write_bps"], 30);
    let new = reader.resource_trend(42, 8, 0, 10).unwrap();
    assert_eq!(new.len(), 1);
    assert_eq!(new[0]["write_bps"], 20);
}

#[test]
fn transitions_commit_the_lead_in_before_diagnosis_and_retry_failed_writes() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("genai_events.db");
    let store = GenAISqliteStore::new_with_path(&path, Default::default()).unwrap();
    let reader = GenAISqliteStore::open_read_only_existing(&path).unwrap();
    let mut batch = ResourceBatch::new();
    let mut alert = point(2, 7, 20);
    alert.1.finding = Some(json!({
        "process_start_ticks":7, "events":[{"state":"triggered"}],
        "file_diagnosis":{"status":"pending"}
    }));
    batch.rows.extend([point(1, 7, 10), alert]);
    assert!(batch.due(batch.last_flush));
    batch.flush(&reader, |_, _| panic!("scheduled before commit"));
    assert!(batch.due(batch.last_flush));
    let mut scheduled = 0;
    batch.flush(&store, |sample, _| {
        scheduled += 1;
        assert_eq!(sample.timestamp_ns, 2);
        assert_eq!(reader.resource_trend(42, 7, 0, 10).unwrap().len(), 2);
        let events = reader.resource_anomalies(0, 10, None, None, 10).unwrap();
        assert_eq!(events[0]["file_diagnosis"]["status"], "pending");
    });
    assert_eq!(scheduled, 1);
    let mut recovery = point(3, 7, 0);
    recovery.1.finding = Some(json!({"process_start_ticks":7,"events":[{"state":"recovered"}]}));
    batch.rows.push(recovery);
    assert!(batch.due(batch.last_flush));
    batch.flush(&store, |_, _| panic!("unexpected diagnosis"));
    let events = reader.resource_anomalies(0, 10, None, None, 10).unwrap();
    assert_eq!(events.len(), 2);
    assert_eq!(events[0]["events"][0]["state"], "recovered");
}

#[test]
fn full_batches_prefer_transitions_when_the_store_stays_unavailable() {
    let dir = tempfile::tempdir().unwrap();
    let path = dir.path().join("genai_events.db");
    let _store = GenAISqliteStore::new_with_path(&path, Default::default()).unwrap();
    let reader = GenAISqliteStore::open_read_only_existing(&path).unwrap();
    let mut batch = ResourceBatch::new();
    batch
        .rows
        .extend((0..MAX_PENDING_ROWS).map(|i| point(i as i64, 1, 10)));
    assert!(batch.due(batch.last_flush));
    batch.rows[0].1.finding = Some(json!({"events":[{"kind":"sustained_cpu"}]}));
    batch.rows.push(point(2048, 1, 20));
    batch.flush(&reader, |_, _| unreachable!());
    assert_eq!(batch.rows.len(), MAX_PENDING_ROWS);
    assert!(batch.rows[0].1.finding.is_some());
    assert_eq!(batch.rows[1].0.timestamp_ns, 2);
}
