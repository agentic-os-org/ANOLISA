//! Tests for the shared reuse-label operations, run against real SQLite stores
//! so the skip-unchanged path and the filter translation are exercised end to
//! end rather than mocked.

use std::path::PathBuf;

use agentsight_trajectory_collector::{TrajectoryRecord, TrajectoryStore};

use super::*;
use crate::reuse::label::LabelAction;

#[actix_web::test]
async fn a_delayed_model_response_cannot_replace_a_newer_trajectory_verdict() {
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::sync::Arc;
    use std::time::{Duration, Instant};

    for change_source in [false, true] {
        let (trajectories, labels) = stores(if change_source {
            "judge-revision"
        } else {
            "judge-unchanged"
        });
        let trajectories = Arc::new(trajectories);
        let labels = Arc::new(labels);
        insert(&trajectories, "s1", &failing_atif());
        run_triage(
            Some(&trajectories),
            &labels,
            &TriageQuery::default(),
            &TriageConfig::default(),
        )
        .unwrap();
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        listener.set_nonblocking(true).unwrap();
        let url = format!("http://{}/v1", listener.local_addr().unwrap());
        let source = Arc::clone(&trajectories);
        let destination = Arc::clone(&labels);
        let server = std::thread::spawn(move || {
            let deadline = Instant::now() + Duration::from_secs(10);
            let mut stream = loop {
                match listener.accept() {
                    Ok((stream, _)) => break stream,
                    Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                        assert!(Instant::now() < deadline, "client did not send its request");
                        std::thread::sleep(Duration::from_millis(5));
                    }
                    Err(error) => panic!("accept: {error}"),
                }
            };
            stream
                .set_read_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            stream
                .set_write_timeout(Some(Duration::from_secs(5)))
                .unwrap();
            let mut bytes = Vec::new();
            let header_end = loop {
                let mut buffer = [0; 4096];
                let n = stream.read(&mut buffer).unwrap();
                assert!(n > 0);
                bytes.extend_from_slice(&buffer[..n]);
                if let Some(end) = bytes.windows(4).position(|w| w == b"\r\n\r\n") {
                    break end + 4;
                }
            };
            let headers = std::str::from_utf8(&bytes[..header_end]).unwrap();
            let length: usize = headers
                .lines()
                .find_map(|line| {
                    let (key, value) = line.split_once(':')?;
                    key.eq_ignore_ascii_case("content-length")
                        .then(|| value.trim().parse().unwrap())
                })
                .unwrap();
            while bytes.len() < header_end + length {
                let mut buffer = [0; 4096];
                let n = stream.read(&mut buffer).unwrap();
                assert!(n > 0);
                bytes.extend_from_slice(&buffer[..n]);
            }
            let request: serde_json::Value = serde_json::from_slice(&bytes[header_end..]).unwrap();
            assert!(request["messages"].to_string().contains("looking"));
            // This happens after the old document was sent and before its answer.
            if change_source {
                insert(&source, "s1", &substantive_atif());
                run_triage(
                    Some(&source),
                    &destination,
                    &TriageQuery {
                        session_id: Some("s1".into()),
                        limit: None,
                    },
                    &TriageConfig::default(),
                )
                .unwrap();
            }
            let verdict = serde_json::json!({"label":"bad","reason":"fixture old response","cited_steps":[2]});
            let body = serde_json::json!({"id":"fixture","object":"chat.completion","created":0,"model":"fixture",
                "choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":verdict.to_string()}}],
                "usage":{"prompt_tokens":10,"completion_tokens":10,"total_tokens":20}}).to_string();
            write!(stream, "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).unwrap();
        });
        let client = LlmClient::with_config(url, "fixture-placeholder", "fixture");
        let report = actix_web::rt::time::timeout(
            Duration::from_secs(15),
            run_judgements(&trajectories, &labels, &client, &JudgeQuery::default()),
        )
        .await
        .unwrap()
        .unwrap();
        server.join().unwrap();
        let row = labels.get_label("s1").unwrap().unwrap();
        if change_source {
            assert_eq!(report.judged, 0);
            assert_eq!(report.skipped, 1);
            assert_eq!(report.judged_bad, 0);
            assert_eq!(row.auto_label, TrajectoryLabel::Good);
            assert!(row.llm_label.is_none());
            assert!(
                labels
                    .events("s1")
                    .unwrap()
                    .iter()
                    .all(|e| e.action != "llm_judge")
            );
        } else {
            assert_eq!(report.judged, 1);
            assert_eq!(row.llm_label, Some(TrajectoryLabel::Bad));
        }
    }
}

fn tmp_dir(tag: &str) -> PathBuf {
    let dir = std::env::temp_dir().join(format!("reuse-api-{tag}-{}", std::process::id()));
    let _ = std::fs::remove_dir_all(&dir);
    std::fs::create_dir_all(&dir).unwrap();
    dir
}

/// Both stores as production opens them, so these tests also cover the
/// private-directory entry point rather than a test-only shortcut.
fn stores(tag: &str) -> (TrajectoryStore, ReuseStore) {
    let dir = tmp_dir(tag);
    let trajectories = TrajectoryStore::new_with_path(&dir.join("trajectories.db")).unwrap();
    let labels = ReuseStore::open_private(dir.join(".agentsight-private")).unwrap();
    (trajectories, labels)
}

/// A trivial one-shot exchange: no tools, one user turn, short answer.
fn trivial_atif() -> String {
    r#"{"schema_version": "ATIF-v1.7", "agent": {"name": "t"}, "steps": [
        {"step_id": 1, "source": "user", "message": "1+1"},
        {"step_id": 2, "source": "agent", "message": "2"}
    ]}"#
    .to_string()
}

/// A trajectory with a successful tool call, which cannot be `useless`.
fn substantive_atif() -> String {
    r#"{"schema_version": "ATIF-v1.7", "agent": {"name": "t"}, "steps": [
        {"step_id": 1, "source": "user", "message": "check the file"},
        {"step_id": 2, "source": "agent", "message": "looking",
         "tool_calls": [{"tool_call_id": "c1", "function_name": "bash", "arguments": "{}"}],
         "observation": {"results": [{"source_call_id": "c1", "content": "ok\nExit code 0"}]}}
    ]}"#
    .to_string()
}

/// A trajectory whose tool call reports a non-zero exit code. The rules cannot
/// tell whether the round still delivered, so it comes out `unknown`.
fn failing_atif() -> String {
    r#"{"schema_version": "ATIF-v1.7", "agent": {"name": "t"}, "steps": [
        {"step_id": 1, "source": "user", "message": "check the file"},
        {"step_id": 2, "source": "agent", "message": "looking",
         "tool_calls": [{"tool_call_id": "c1", "function_name": "bash", "arguments": "{}"}],
         "observation": {"results": [{"source_call_id": "c1", "content": "nope\nExit code 1"}]}}
    ]}"#
    .to_string()
}

/// Inserts a trajectory, asserting the fixture is valid ATIF first.
///
/// A malformed fixture would otherwise land in the `unparsable` bucket and the
/// test would carry on against zero rows, reporting whatever the caller happened
/// not to assert. Use [`insert_raw`] when the malformed payload is the point.
fn insert(store: &TrajectoryStore, session_id: &str, atif_json: &str) {
    serde_json::from_str::<agentsight_atif::AtifTrajectory>(atif_json)
        .unwrap_or_else(|e| panic!("fixture for {session_id} is not valid ATIF: {e}"));
    insert_raw(store, session_id, atif_json);
}

fn insert_raw(store: &TrajectoryStore, session_id: &str, atif_json: &str) {
    store
        .upsert_trajectory(&TrajectoryRecord {
            session_id: session_id.to_string(),
            schema_version: "ATIF-v1.7".to_string(),
            agent_name: "t".to_string(),
            model_name: None,
            num_steps: 2,
            total_prompt_tokens: None,
            total_completion_tokens: None,
            start_time: None,
            end_time: None,
            first_user_message: None,
            last_user_message: None,
            atif_json: atif_json.to_string(),
            project: "p".to_string(),
            source: "qoder".to_string(),
            is_subagent: false,
            file_path: format!("/tmp/{session_id}.jsonl"),
            file_size: 1,
            file_mtime_ns: 1,
        })
        .unwrap();
}

#[test]
fn unchanged_decision_owned_rows_regain_the_verified_fast_path() {
    for model_decision in [false, true] {
        let (trajectories, labels) = stores(if model_decision {
            "checked-model-decision"
        } else {
            "checked-human-decision"
        });
        insert(&trajectories, "checked", &substantive_atif());
        let config = TriageConfig::default();
        run_triage(
            Some(&trajectories),
            &labels,
            &TriageQuery::default(),
            &config,
        )
        .unwrap();
        if model_decision {
            labels
                .record_judgement(
                    "checked",
                    &crate::reuse::judge::JudgeVerdict {
                        label: TrajectoryLabel::Good,
                        reason: "fixture".into(),
                        cited_steps: vec![2],
                        downgraded: false,
                    },
                )
                .unwrap();
        } else {
            labels
                .apply_decision("checked", LabelAction::Confirm, "fixture", None)
                .unwrap();
        }
        let collected =
            trajectories.list_summaries(None, None, None, 1).unwrap()[0].collected_at_ns;
        let before = labels.get_label("checked").unwrap().unwrap();
        assert!(!is_fresh(&before, &config.version(), collected));
        let report = run_triage(
            Some(&trajectories),
            &labels,
            &TriageQuery::default(),
            &config,
        )
        .unwrap();
        assert_eq!(report.unchanged, 1);
        assert_eq!(report.labelled, 0);
        let after = labels.get_label("checked").unwrap().unwrap();
        assert_eq!(after.updated_at_ns, before.updated_at_ns);
        assert_eq!(after.triage_checked_at_ns, Some(collected));
        assert!(is_fresh(&after, &config.version(), collected));
        assert!(!is_fresh(&after, &config.version(), collected + 1));
        assert!(!is_fresh(&after, "different-rules", collected));
    }
}

#[test]
fn decisions_after_recollection_do_not_mark_old_triage_fresh() {
    for model_decision in [false, true] {
        let (trajectories, labels) = stores(if model_decision {
            "model-freshness"
        } else {
            "human-freshness"
        });
        let config = TriageConfig::default();
        insert(&trajectories, "s1", &failing_atif());
        run_triage(
            Some(&trajectories),
            &labels,
            &TriageQuery::default(),
            &config,
        )
        .unwrap();
        insert(&trajectories, "s1", &substantive_atif());
        if model_decision {
            labels
                .record_judgement(
                    "s1",
                    &crate::reuse::judge::JudgeVerdict {
                        label: TrajectoryLabel::Bad,
                        reason: "old assessment".into(),
                        cited_steps: vec![2],
                        downgraded: false,
                    },
                )
                .unwrap();
        } else {
            labels
                .apply_decision(
                    "s1",
                    LabelAction::Override(TrajectoryLabel::Bad),
                    "fixture",
                    None,
                )
                .unwrap();
        }
        let report = run_triage(
            Some(&trajectories),
            &labels,
            &TriageQuery::default(),
            &config,
        )
        .unwrap();
        assert_eq!(
            report.labelled, 1,
            "later decisions must not hide changed content"
        );
        let stored = labels.get_label("s1").unwrap().unwrap();
        assert_eq!(stored.auto_label, TrajectoryLabel::Good);
        assert_eq!(
            stored.source_content_hash,
            content_hash(&substantive_atif())
        );
        assert!(
            stored.llm_label.is_none(),
            "old model judgement is invalidated"
        );
        assert_eq!(
            stored.human_label,
            (!model_decision).then_some(TrajectoryLabel::Bad)
        );
        let repeat = run_triage(
            Some(&trajectories),
            &labels,
            &TriageQuery::default(),
            &config,
        )
        .unwrap();
        assert_eq!(repeat.labelled, 0);
        assert_eq!(repeat.unchanged, 1);
    }
}

#[test]
fn triage_labels_every_trajectory_and_reports_the_split() {
    let (trajectories, labels) = stores("split");
    insert(&trajectories, "trivial", &trivial_atif());
    insert(&trajectories, "real", &substantive_atif());

    let report = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();

    assert_eq!(report.examined, 2);
    assert_eq!(report.labelled, 2);
    assert_eq!(report.auto_useless, 1);
    assert_eq!(report.auto_good, 1);
    // Compared against the config rather than a literal: the point is that the
    // report records the version actually used, not which version that is today.
    assert_eq!(report.triage_version, TriageConfig::default().version());
    assert!(!report.truncated);
}

#[test]
fn triage_reports_truncation_only_when_work_was_left_out() {
    // `truncated` tells the caller to continue. It must mean "more rows still
    // need triage", not merely "more rows exist": already-fresh rows are
    // walked over without consuming the window, so their presence alone is
    // not truncation.
    let (trajectories, labels) = stores("truncation");
    for id in ["s1", "s2", "s3", "s4"] {
        insert(&trajectories, id, &substantive_atif());
        std::thread::sleep(std::time::Duration::from_millis(2));
    }
    let query = TriageQuery {
        limit: Some(2),
        ..TriageQuery::default()
    };
    let config = TriageConfig::default();

    let first = run_triage(Some(&trajectories), &labels, &query, &config).unwrap();
    assert_eq!(first.examined, 2);
    assert_eq!(first.labelled, 2);
    assert!(first.truncated, "two rows still need triage");

    // The repeat run picks up exactly the rows left behind and then stops
    // reporting truncation, even though the store still holds more rows than
    // the limit.
    let second = run_triage(Some(&trajectories), &labels, &query, &config).unwrap();
    assert_eq!(second.labelled, 2);
    assert_eq!(second.unchanged, 2);
    assert_eq!(second.examined, 4);
    assert!(!second.truncated, "the backlog has been worked off");
}

#[test]
fn repeated_runs_reach_trajectories_beyond_the_first_page() {
    // The batch window used to be the newest `limit` rows whatever their
    // state, so a repeat run re-examined the same already-labelled page,
    // counted it `unchanged` and returned `truncated` again. A trajectory
    // older than that page could never be labelled, and therefore never
    // appeared under `?label=` filtering.
    let (trajectories, labels) = stores("continue");
    insert(&trajectories, "older", &substantive_atif());
    std::thread::sleep(std::time::Duration::from_millis(2));
    insert(&trajectories, "middle", &substantive_atif());
    std::thread::sleep(std::time::Duration::from_millis(2));
    insert(&trajectories, "newest", &substantive_atif());
    let query = TriageQuery {
        limit: Some(2),
        ..TriageQuery::default()
    };
    let config = TriageConfig::default();

    let first = run_triage(Some(&trajectories), &labels, &query, &config).unwrap();
    assert_eq!(first.labelled, 2, "the newest page is labelled");
    assert!(first.truncated, "the oldest row did not fit the window");
    assert!(
        labels.get_label("older").unwrap().is_none(),
        "precondition: the third row starts unlabelled"
    );

    let second = run_triage(Some(&trajectories), &labels, &query, &config).unwrap();
    assert!(
        labels.get_label("older").unwrap().is_some(),
        "a repeat run must reach past the already-labelled page"
    );
    assert_eq!(second.labelled, 1);
    assert_eq!(second.unchanged, 2);
    assert!(
        !second.truncated,
        "with every row labelled there is nothing left to continue"
    );
}

#[test]
fn a_re_collection_with_identical_bytes_does_not_hold_the_window() {
    // The collector bumps `collected_at_ns` on every upsert, even when the
    // bytes are identical. The unchanged fast path used to leave the label's
    // update time behind, so every later run re-examined that row, filled the
    // `limit` window with it and starved older trajectories.
    let (trajectories, labels) = stores("recollected");
    insert(&trajectories, "older", &substantive_atif());
    std::thread::sleep(std::time::Duration::from_millis(2));
    insert(&trajectories, "newest", &substantive_atif());
    let query = TriageQuery {
        limit: Some(1),
        ..TriageQuery::default()
    };
    let config = TriageConfig::default();

    let first = run_triage(Some(&trajectories), &labels, &query, &config).unwrap();
    assert_eq!(first.labelled, 1, "the newest row fills the window");
    assert!(first.truncated);

    // Re-collect the newest row with the same bytes: the collector timestamp
    // moves, the content hash does not.
    std::thread::sleep(std::time::Duration::from_millis(2));
    insert(&trajectories, "newest", &substantive_atif());

    let second = run_triage(Some(&trajectories), &labels, &query, &config).unwrap();
    assert_eq!(second.unchanged, 1);
    assert_eq!(
        second.labelled, 0,
        "the re-collected row still filled the window"
    );
    assert!(second.truncated);
    assert!(
        labels.get_label("older").unwrap().is_none(),
        "precondition: the older row is still unlabelled"
    );

    // The second run verified the identical bytes and recorded that version,
    // so this run skips the row during the scan and reaches the older work.
    let third = run_triage(Some(&trajectories), &labels, &query, &config).unwrap();
    assert_eq!(third.unchanged, 1);
    assert_eq!(
        third.labelled, 1,
        "the verified row must not occupy the window"
    );
    assert!(!third.truncated);
    assert!(labels.get_label("older").unwrap().is_some());
}

#[test]
fn a_second_run_over_unchanged_content_relabels_nothing() {
    // What makes the endpoint safe to poll: identical bytes under identical
    // rules cannot produce a different verdict, so the work is skipped.
    let (trajectories, labels) = stores("idempotent");
    insert(&trajectories, "s1", &substantive_atif());
    let config = TriageConfig::default();

    let first = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &config,
    )
    .unwrap();
    assert_eq!(first.labelled, 1);
    assert_eq!(first.unchanged, 0);

    let second = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &config,
    )
    .unwrap();
    assert_eq!(second.labelled, 0);
    assert_eq!(second.unchanged, 1);
}

#[test]
fn changing_the_threshold_forces_a_relabel() {
    let (trajectories, labels) = stores("recalibrate");
    insert(&trajectories, "s1", &trivial_atif());

    let strict = TriageConfig::default();
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &strict,
    )
    .unwrap();

    // A threshold of one character no longer treats the short answer as
    // throwaway, and the version carries the threshold, so the row is recomputed
    // rather than left resting on the old cutoff.
    let loose = TriageConfig { max_agent_len: 1 };
    let report = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &loose,
    )
    .unwrap();
    assert_eq!(report.labelled, 1);
    assert_eq!(report.unchanged, 0);
    assert_eq!(report.auto_useless, 0);
}

#[test]
fn edited_content_forces_a_relabel() {
    let (trajectories, labels) = stores("recollect");
    insert(&trajectories, "s1", &trivial_atif());
    let config = TriageConfig::default();
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &config,
    )
    .unwrap();

    // The user carried the topic forward, so the trajectory is no longer a
    // one-shot exchange and must not stay `useless`.
    insert(
        &trajectories,
        "s1",
        r#"{"schema_version": "ATIF-v1.7", "agent": {"name": "t"}, "steps": [
            {"step_id": 1, "source": "user", "message": "1+1"},
            {"step_id": 2, "source": "agent", "message": "2"},
            {"step_id": 3, "source": "user", "message": "now the real question"},
            {"step_id": 4, "source": "agent", "message": "here you go"}
        ]}"#,
    );
    let report = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &config,
    )
    .unwrap();
    assert_eq!(report.labelled, 1);
    assert_eq!(report.auto_useless, 0);
}

#[test]
fn a_human_decision_survives_a_relabel_and_is_reported() {
    // The canonical disagreement: the rules could not tell, a person looked and
    // said it was fine. Their verdict must stay in force and stay visible.
    let (trajectories, labels) = stores("human");
    insert(&trajectories, "s1", &failing_atif());
    let config = TriageConfig::default();
    let first = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &config,
    )
    .unwrap();
    assert_eq!(first.auto_unknown, 1);

    labels
        .apply_decision(
            "s1",
            LabelAction::Override(TrajectoryLabel::Good),
            "alice",
            Some("工具报错是预期的".to_string()),
        )
        .unwrap();

    // Reported on the skip path, not only when a row is rewritten.
    let repeat = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &config,
    )
    .unwrap();
    assert_eq!(repeat.unchanged, 1);
    assert_eq!(repeat.human_overrides_in_force, 1);

    // And on the recompute path, where the rules still disagree.
    let loose = TriageConfig { max_agent_len: 1 };
    let report = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &loose,
    )
    .unwrap();
    assert_eq!(report.labelled, 1);
    assert_eq!(report.human_overrides_in_force, 1);

    let view = &list_sessions(&labels, &SessionsQuery::default()).unwrap()[0];
    assert_eq!(view.effective_label, "good");
    // The rules' own verdict is still on the row, which is what the misfire
    // statistics are counted from.
    assert_eq!(view.auto_label, "unknown");
    assert_eq!(view.confirm_state, "overridden");
    assert!(view.human_backed);
}

#[test]
fn triage_can_target_one_trajectory() {
    let (trajectories, labels) = stores("targeted");
    insert(&trajectories, "wanted", &substantive_atif());
    insert(&trajectories, "other", &substantive_atif());

    let report = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery {
            session_id: Some("wanted".to_string()),
            ..TriageQuery::default()
        },
        &TriageConfig::default(),
    )
    .unwrap();
    assert_eq!(report.examined, 1);
    assert!(labels.get_label("wanted").unwrap().is_some());
    assert!(labels.get_label("other").unwrap().is_none());
}

#[test]
fn a_targeted_run_on_a_missing_trajectory_is_reported_not_invented() {
    let (trajectories, labels) = stores("missing");
    let report = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery {
            session_id: Some("gone".to_string()),
            ..TriageQuery::default()
        },
        &TriageConfig::default(),
    )
    .unwrap();
    assert_eq!(report.missing, 1);
    assert_eq!(report.labelled, 0);
    assert!(labels.get_label("gone").unwrap().is_none());
}

#[test]
fn unparsable_content_is_counted_and_skipped() {
    let (trajectories, labels) = stores("unparsable");
    insert_raw(&trajectories, "broken", "{not json");
    let report = run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();
    assert_eq!(report.unparsable, 1);
    assert_eq!(report.labelled, 0);
}

#[test]
fn a_missing_trajectory_store_is_reported_as_configuration_not_failure() {
    let (_trajectories, labels) = stores("nostore");
    let err = run_triage(
        None,
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap_err();
    assert!(matches!(err, ReuseApiError::TrajectoriesUnavailable));
}

#[test]
fn listing_filters_on_the_effective_label() {
    let (trajectories, labels) = stores("filter");
    insert(&trajectories, "trivial", &trivial_atif());
    insert(&trajectories, "real", &substantive_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();

    let useless = list_sessions(
        &labels,
        &SessionsQuery {
            label: Some("useless".to_string()),
            ..SessionsQuery::default()
        },
    )
    .unwrap();
    assert_eq!(useless.len(), 1);
    assert_eq!(useless[0].session_id, "trivial");

    let both = list_sessions(
        &labels,
        &SessionsQuery {
            label: Some("useless, good".to_string()),
            ..SessionsQuery::default()
        },
    )
    .unwrap();
    assert_eq!(both.len(), 2);
}

#[test]
fn an_unknown_filter_value_is_rejected_rather_than_returning_nothing() {
    // Silently returning an empty list reads as "no such trajectories", which
    // sends the reader looking in the wrong place.
    let (_trajectories, labels) = stores("badparam");
    let err = list_sessions(
        &labels,
        &SessionsQuery {
            label: Some("goodish".to_string()),
            ..SessionsQuery::default()
        },
    )
    .unwrap_err();
    assert!(matches!(
        err,
        ReuseApiError::BadParameter { field: "label", .. }
    ));

    let err = list_sessions(
        &labels,
        &SessionsQuery {
            confirm_state: Some("maybe".to_string()),
            ..SessionsQuery::default()
        },
    )
    .unwrap_err();
    assert!(matches!(
        err,
        ReuseApiError::BadParameter {
            field: "confirm_state",
            ..
        }
    ));
}

#[test]
fn limits_are_clamped_not_trusted() {
    assert_eq!(clamp(None, 200, 2_000), 200);
    assert_eq!(clamp(Some(0), 200, 2_000), 200);
    assert_eq!(clamp(Some(-5), 200, 2_000), 200);
    assert_eq!(clamp(Some(50), 200, 2_000), 50);
    assert_eq!(clamp(Some(9_999), 200, 2_000), 2_000);
}

#[test]
fn the_content_hash_tracks_every_byte() {
    let a = content_hash("{\"a\":1}");
    assert_eq!(a, content_hash("{\"a\":1}"));
    // Whitespace the parser would ignore still changes the digest: a rule added
    // later may care, and treating any byte change as a change is the cheap
    // answer.
    assert_ne!(a, content_hash("{\"a\": 1}"));
    assert_eq!(a.len(), 64);
}

// ─── Human decisions ─────────────────────────────────────────────────────────

fn decision(action: &str, label: Option<&str>) -> LabelDecisionRequest {
    LabelDecisionRequest {
        action: action.to_string(),
        label: label.map(str::to_string),
        reason: None,
        decided_by: Some("alice".to_string()),
    }
}

#[test]
fn a_person_is_the_only_way_to_reach_bad() {
    // The deterministic rules never accuse, so this is the whole path to `bad`.
    let (trajectories, labels) = stores("to-bad");
    insert(&trajectories, "s1", &failing_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();
    let before = &list_sessions(&labels, &SessionsQuery::default()).unwrap()[0];
    assert_ne!(before.effective_label, "bad");

    let after = apply_label(&labels, "s1", &decision("override", Some("bad"))).unwrap();
    assert_eq!(after.effective_label, "bad");
    assert_eq!(after.confirm_state, "overridden");
    assert!(after.human_backed);
    // The rules' own verdict survives for the misfire statistics.
    assert_eq!(after.auto_label, "unknown");
}

#[test]
fn confirming_endorses_the_automatic_verdict() {
    let (trajectories, labels) = stores("confirm-one");
    insert(&trajectories, "s1", &substantive_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();

    let after = apply_label(&labels, "s1", &decision("confirm", None)).unwrap();
    assert_eq!(after.confirm_state, "confirmed");
    assert_eq!(after.effective_label, after.auto_label);
    assert!(after.human_backed);
}

#[test]
fn an_override_without_a_label_is_rejected() {
    let (trajectories, labels) = stores("no-label");
    insert(&trajectories, "s1", &substantive_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();
    let err = apply_label(&labels, "s1", &decision("override", None)).unwrap_err();
    // Reported as missing rather than unrecognised: the caller has to add the
    // field, not correct it.
    assert!(matches!(
        err,
        ReuseApiError::MissingParameter { field: "label" }
    ));
    assert_eq!(err.http_status(), 400);
}

#[test]
fn a_person_may_not_assign_unknown() {
    // `unknown` means the rules could not tell, which is not a verdict someone
    // who has read the trajectory would be asserting.
    let (trajectories, labels) = stores("no-unknown");
    insert(&trajectories, "s1", &substantive_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();
    let err = apply_label(&labels, "s1", &decision("override", Some("unknown"))).unwrap_err();
    assert!(matches!(
        err,
        ReuseApiError::BadParameter { field: "label", .. }
    ));
}

#[test]
fn an_unknown_action_is_rejected() {
    let (_trajectories, labels) = stores("bad-action");
    let err = apply_label(&labels, "s1", &decision("maybe", None)).unwrap_err();
    assert!(matches!(
        err,
        ReuseApiError::BadParameter {
            field: "action",
            ..
        }
    ));
}

#[test]
fn deciding_on_an_untriaged_trajectory_is_refused() {
    // A human verdict with no automatic verdict beside it cannot later be
    // checked for rule misfires, so the row must exist first.
    let (_trajectories, labels) = stores("decide-missing");
    let err = apply_label(&labels, "ghost", &decision("confirm", None)).unwrap_err();
    assert!(matches!(
        err,
        ReuseApiError::Store(crate::reuse::ReuseStoreError::UnknownSession(_))
    ));
    // A wrong id is the caller's mistake. Answering 500 would leave them unable
    // to tell it from a broken database.
    assert_eq!(err.http_status(), 404);
    assert_eq!(err.code(), "session_not_labelled");
}

#[test]
fn batch_confirm_skips_missing_ids() {
    let (trajectories, labels) = stores("batch");
    insert(&trajectories, "s1", &substantive_atif());
    insert(&trajectories, "s2", &trivial_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();

    let confirmed = confirm_labels(
        &labels,
        &BatchConfirmRequest {
            session_ids: vec!["s1".to_string(), "ghost".to_string(), "s2".to_string()],
            decided_by: None,
        },
    )
    .unwrap();
    assert_eq!(confirmed, vec!["s1".to_string(), "s2".to_string()]);
}

#[test]
fn overriding_feeds_the_rule_misfire_statistics() {
    let (trajectories, labels) = stores("stats");
    insert(&trajectories, "s1", &failing_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();
    // The failing call contributes its rule id to the row.
    assert!(
        !list_sessions(&labels, &SessionsQuery::default()).unwrap()[0]
            .auto_rules
            .is_empty()
    );

    assert!(
        label_stats(&labels).unwrap().is_empty(),
        "nothing decided yet"
    );
    apply_label(&labels, "s1", &decision("override", Some("good"))).unwrap();
    let stats = label_stats(&labels).unwrap();
    assert!(!stats.is_empty());
    assert!(stats.iter().all(|s| s.overridden == 1 && s.confirmed == 0));
}

#[test]
fn a_label_removed_during_the_unchanged_path_is_not_a_batch_failure() {
    // Retention deletes the oldest unconfirmed rows, which is exactly the
    // population on the unchanged fast path, so a row can vanish after the
    // window listed it. That skips the row; a real store failure still fails
    // the batch.
    assert!(
        tolerate_removed_label(Err(crate::reuse::ReuseStoreError::UnknownSession(
            "s1".to_string()
        )))
        .is_ok()
    );
    assert!(
        tolerate_removed_label(Err(crate::reuse::ReuseStoreError::Poisoned)).is_err(),
        "a real store error must still fail the batch"
    );
}

#[actix_web::test]
async fn run_judgements_skips_stale_rows_without_consuming_limit() {
    use std::io::{Read, Write};
    use std::net::TcpListener;
    use std::time::{Duration, Instant};

    let (trajectories, labels) = stores("judge-skip-budget");
    insert(&trajectories, "eligible-old", &failing_atif());
    insert(&trajectories, "eligible-new", &failing_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();

    // Ensure the stale rows sort strictly ahead of both eligible rows.
    std::thread::sleep(Duration::from_millis(2));
    insert(&trajectories, "stale-1", &failing_atif());
    insert(&trajectories, "stale-2", &failing_atif());
    run_triage(
        Some(&trajectories),
        &labels,
        &TriageQuery::default(),
        &TriageConfig::default(),
    )
    .unwrap();

    // Mutate stale rows in trajectories.db without re-triaging so their stored
    // source_content_hash no longer matches.
    let updated_atif = failing_atif().replace("check the file", "check the updated file");
    insert(&trajectories, "stale-1", &updated_atif);
    insert(&trajectories, "stale-2", &updated_atif);

    let listener = TcpListener::bind("127.0.0.1:0").unwrap();
    listener.set_nonblocking(true).unwrap();
    let url = format!("http://{}/v1", listener.local_addr().unwrap());
    let finished = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
    let server_finished = std::sync::Arc::clone(&finished);
    let server = std::thread::spawn(move || {
        let deadline = Instant::now() + Duration::from_secs(10);
        let mut stream = loop {
            match listener.accept() {
                Ok((stream, _)) => break stream,
                Err(error) if error.kind() == std::io::ErrorKind::WouldBlock => {
                    if server_finished.load(std::sync::atomic::Ordering::Acquire) {
                        return;
                    }
                    assert!(Instant::now() < deadline, "client did not send its request");
                    std::thread::sleep(Duration::from_millis(5));
                }
                Err(error) => panic!("accept: {error}"),
            }
        };
        stream
            .set_read_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        stream
            .set_write_timeout(Some(Duration::from_secs(5)))
            .unwrap();
        let mut bytes = Vec::new();
        let header_end = loop {
            let mut buffer = [0; 4096];
            let n = stream.read(&mut buffer).unwrap();
            assert!(n > 0);
            bytes.extend_from_slice(&buffer[..n]);
            if let Some(end) = bytes.windows(4).position(|w| w == b"\r\n\r\n") {
                break end + 4;
            }
        };
        let headers = std::str::from_utf8(&bytes[..header_end]).unwrap();
        let length: usize = headers
            .lines()
            .find_map(|line| {
                let (key, value) = line.split_once(':')?;
                key.eq_ignore_ascii_case("content-length")
                    .then(|| value.trim().parse().unwrap())
            })
            .unwrap();
        while bytes.len() < header_end + length {
            let mut buffer = [0; 4096];
            let n = stream.read(&mut buffer).unwrap();
            assert!(n > 0);
            bytes.extend_from_slice(&buffer[..n]);
        }
        let verdict =
            serde_json::json!({"label":"bad","reason":"fixture failure","cited_steps":[2]});
        let body = serde_json::json!({
            "id":"fixture","object":"chat.completion","created":0,"model":"fixture",
            "choices":[{"index":0,"finish_reason":"stop","message":{"role":"assistant","content":verdict.to_string()}}],
            "usage":{"prompt_tokens":10,"completion_tokens":10,"total_tokens":20}
        })
        .to_string();
        write!(
            stream,
            "HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
            body.len()
        )
        .unwrap();
    });

    let client = LlmClient::with_config(url, "fixture-placeholder", "fixture");
    let report = actix_web::rt::time::timeout(
        Duration::from_secs(15),
        run_judgements(
            &trajectories,
            &labels,
            &client,
            &JudgeQuery {
                session_ids: None,
                limit: Some(1),
            },
        ),
    )
    .await
    .unwrap()
    .unwrap();
    finished.store(true, std::sync::atomic::Ordering::Release);
    server.join().unwrap();

    assert_eq!(report.examined, 3);
    assert_eq!(report.skipped, 2);
    assert_eq!(report.judged, 1);
    assert_eq!(report.judged_bad, 1);
    // Respect limit=1 on actual judge calls: only one of the two eligible rows is judged.
    let judged_count = ["eligible-old", "eligible-new"]
        .into_iter()
        .filter(|id| labels.get_label(id).unwrap().unwrap().llm_label.is_some())
        .count();
    assert_eq!(judged_count, 1);
}
