//! Trajectory collector — periodically scans supported local Agent sessions,
//! converts JSONL or Hermes SQLite state to ATIF v1.7, and persists them into a
//! dedicated SQLite database.
//!
//! Pure user-space (no eBPF, no inotify): the main crate spawns
//! [`run_collector_loop`] on a named thread when
//! `features.trajectory_collection.enabled` is set; the shared stop flag
//! (`running`) terminates the loop on shutdown.

pub mod atif;
pub mod cline;
pub mod codex;
pub mod discovery;
pub mod gemini;
mod hermes;
mod hermes_convert;
#[cfg(test)]
mod hermes_tests;
pub mod qoder;
pub mod store;

pub use store::{
    has_user_authored_text, strip_system_context, StepContext, StepHit, StepScanFilter,
    StepScanOutcome, StepView, TrajectoryAgentActivitySummary, TrajectoryFilters,
    TrajectoryMaintenancePolicy, TrajectoryMaintenanceReport, TrajectoryRecord, TrajectoryStore,
    TrajectorySummary,
};

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::time::{Duration, UNIX_EPOCH};

use anyhow::{Context, Result};

use discovery::DiscoveredSession;

/// Collector runtime configuration (resolved by the main crate from
/// `agentsight.json`).
#[derive(Debug, Clone)]
pub struct CollectorConfig {
    /// Seconds between two scan rounds.
    pub scan_interval_secs: u64,
    /// 可选的会话根目录、Claude 工作区父目录或 Hermes 数据库位置。
    /// 未设置时扫描标准目录及 `CLAUDE_CONFIG_DIR`、`HERMES_HOME`。
    pub scan_dirs: Option<Vec<PathBuf>>,
    /// Retention used to skip already-expired source files during scans.
    pub maintenance: TrajectoryMaintenancePolicy,
}

/// Scan-convert-persist loop; returns when `stop` is cleared.
///
/// Runs scans while `stop` is `true` (returning without scanning if `stop` is
/// already `false` on entry), sleeping `scan_interval_secs` between rounds
/// (checking `stop` every second). Database lifecycle is owned by the caller's
/// maintenance worker.
pub fn run_collector_loop(
    store: std::sync::Arc<TrajectoryStore>,
    config: &CollectorConfig,
    stop: &AtomicBool,
) {
    log::info!(
        "Trajectory collector started (interval={}s)",
        config.scan_interval_secs
    );

    while stop.load(Ordering::SeqCst) {
        scan_once(&store, config);
        if !sleep_or_stop(stop, config.scan_interval_secs) {
            break;
        }
    }
    log::info!("Trajectory collector stopped");
}

/// One scan round: discover sessions and ingest new/changed files.
/// Per-file failures are logged and skipped so one bad session never blocks
/// the rest of the round.
pub fn scan_once(store: &TrajectoryStore, config: &CollectorConfig) {
    let sessions = discovery::discover_sessions(config.scan_dirs.as_deref());
    let hermes_databases = hermes::discover_state_databases(config.scan_dirs.as_deref());
    let mut discovered = sessions.len();
    let mut collected = 0usize;
    for session in &sessions {
        match process_session(store, session, config.maintenance.retention_days) {
            Ok(true) => collected += 1,
            Ok(false) => {}
            Err(e) => {
                log::warn!(
                    "Trajectory collect failed for {}: {e}",
                    session.path.display()
                );
            }
        }
    }
    for database in &hermes_databases {
        match hermes::collect_database(store, database, config.maintenance.retention_days) {
            Ok(outcome) => {
                discovered += outcome.sessions;
                collected += outcome.ingested;
            }
            Err(error) => log::warn!(
                "Hermes trajectory collect failed for {}: {error}",
                database.display()
            ),
        }
    }
    if collected > 0 {
        log::info!("Trajectory scan: {collected}/{discovered} session(s) ingested");
    } else {
        log::debug!("Trajectory scan: {discovered} session(s), none changed");
    }
}

/// Ingest a single session file. Returns `Ok(true)` when the row was
/// (re)written, `Ok(false)` when the file is unchanged.
fn process_session(
    store: &TrajectoryStore,
    session: &DiscoveredSession,
    retention_days: u64,
) -> Result<bool> {
    let meta = std::fs::metadata(&session.path)
        .with_context(|| format!("stat {}", session.path.display()))?;
    let file_size = i64::try_from(meta.len()).unwrap_or(i64::MAX);
    let file_mtime_ns = meta
        .modified()
        .ok()
        .and_then(|t| t.duration_since(UNIX_EPOCH).ok())
        .map(|d| i64::try_from(d.as_nanos()).unwrap_or(i64::MAX))
        .unwrap_or(0);

    let file_size = if session.source == "cline" {
        cline::scan_fingerprint(&session.path, &session.project, file_size, file_mtime_ns)?
    } else if session.source == "gemini-cli" {
        gemini::scan_fingerprint(&session.project, file_size, file_mtime_ns)
    } else if session.source == "codex" {
        codex::scan_fingerprint_v2(file_size)
    } else if matches!(
        session.source.as_str(),
        "claude-code" | "qoder" | "qoderwork" | "cursor"
    ) {
        // Recollect raw-size snapshots that lost grouped assistant activity.
        !file_size
    } else {
        file_size
    };
    let file_path = session.path.to_string_lossy().to_string();
    if retention_days > 0 {
        let now_ns = std::time::SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .map(|duration| u64::try_from(duration.as_nanos()).unwrap_or(u64::MAX))
            .unwrap_or(0);
        let cutoff_ns = agentsight_sqlite_lifecycle::retention_cutoff_ns(now_ns, retention_days)?;
        if file_mtime_ns < i64::try_from(cutoff_ns).unwrap_or(i64::MAX) {
            // No `set_file_state` here: the retention decision is recomputed
            // by stat on every scan, and persisting it as `skipped_files`
            // bookkeeping would make the file indistinguishable from a failed
            // conversion — a later widened window would then match the stale
            // size/mtime and never re-admit the now-eligible file.
            return Ok(false);
        }
    }
    if let Some((size, mtime)) = store.get_file_state(&file_path)? {
        if size == file_size && mtime == file_mtime_ns {
            return Ok(false);
        }
    }

    // Read bytes: an agent killed mid-write can leave a partial record whose
    // last bytes cut a multi-byte character, and `read_to_string` would then
    // reject the whole file, losing every complete record before the tail.
    // Lossy decoding turns that tail into a malformed line, which
    // `load_jsonl_events` skips like any other malformed line.
    let content =
        std::fs::read(&session.path).with_context(|| format!("read {}", session.path.display()))?;
    let content = String::from_utf8_lossy(&content);
    // Recognize whole-file formats before JSONL: individual pretty-printed
    // lines can be valid JSON without representing session events.
    let (mut events, complete) = gemini::legacy_document(&content)
        .map(|document| vec![document])
        .or_else(|| cline::record_array(&content))
        .map(|events| (events, true))
        .unwrap_or_else(|| qoder::parse_jsonl_events(&content));
    // A compact Cline writer puts the whole array on one JSONL line.
    cline::normalize_events(&mut events);
    if events.is_empty() {
        // Record file state so persistently corrupted files are not re-read
        // every scan round (they will be retried only when size/mtime change).
        let _ = store.set_file_state(&file_path, file_size, file_mtime_ns);
        anyhow::bail!("no valid JSONL events");
    }

    // Codex rollout files use an envelope schema (`{timestamp,type,payload}`)
    // that needs a dedicated converter; Gemini CLI chats use an append-only
    // record stream with `$`-prefixed correction records; Cline task files
    // hold raw Anthropic message params plus a ui record stream; everything
    // else shares the Claude-style converter.
    let is_codex = session.source == "codex" || codex::is_codex_rollout(&events);
    let is_gemini =
        !is_codex && (session.source == "gemini-cli" || gemini::is_gemini_chat(&events));
    let is_cline = !is_codex && !is_gemini && cline::is_cline_task(&events);
    if is_cline {
        cline::try_append_ui_records(&session.path, &mut events)?;
    }
    let mut trajectory = if is_codex {
        codex::convert_codex_events(&events, &session.source)?
    } else if is_gemini {
        gemini::convert_gemini_events(&events, &session.source)?
    } else if is_cline {
        cline::convert_cline_events(&events, &session.source)?
    } else {
        atif::convert_qoder_events(&events, &session.source)?
    };
    // A partial transcript can contain retained tool evidence without any
    // complete conversation steps. Persist that evidence without inventing
    // user turns; truly empty/unsupported documents still follow the old path.
    let has_unmatched_results = trajectory
        .extra
        .as_ref()
        .and_then(|extra| extra.get("unmatched_tool_results"))
        .and_then(serde_json::Value::as_array)
        .is_some_and(|results| !results.is_empty());
    if trajectory.steps.is_empty() && !has_unmatched_results {
        if is_gemini
            && complete
            && matches!(content, std::borrow::Cow::Borrowed(_))
            && gemini::explicitly_cleared(&events)
        {
            // A successful rewind can remove every turn. The previous
            // snapshot must not survive under the new file fingerprint.
            store.clear_replayed_file(&file_path, file_size, file_mtime_ns)?;
            return Ok(false);
        }
        let _ = store.set_file_state(&file_path, file_size, file_mtime_ns);
        anyhow::bail!(
            "no ATIF steps extracted for source {}; converter support may be missing",
            session.source
        );
    }
    // The discovered id (filename UUID, subagent-composite when nested) is the
    // canonical per-file identity; keep the ATIF document aligned with the
    // primary-key column so both always agree.
    trajectory.session_id = Some(session.session_id.clone());
    // Agent-private info (cwd, message counts, project) rides in `extra`.
    let private = if is_codex {
        codex::extract_private_metadata(&events, &session.project)
    } else if is_gemini {
        gemini::extract_private_metadata(&events, &session.project)
    } else if is_cline {
        cline::extract_private_metadata(&events, &session.project)
    } else {
        qoder::extract_private_metadata(&events, &session.project)
    };
    let extra = trajectory.extra.get_or_insert_with(Default::default);
    extra.extend(private);
    // Codex's flat layout has no per-project directories; use the project
    // derived from the session cwd instead of the "(default)" placeholder.
    let project = extra
        .get("project")
        .and_then(|v| v.as_str())
        .map(String::from)
        .unwrap_or_else(|| session.project.clone());

    let atif_json = serde_json::to_string(&trajectory.to_json_value()?)?;
    // Derived preview columns reuse the same extractor as the legacy-row
    // backfill so both code paths always agree.
    let (first_user_message, last_user_message) = store::extract_user_message_previews(&atif_json);
    let record = TrajectoryRecord {
        session_id: session.session_id.clone(),
        schema_version: trajectory.schema_version.clone(),
        agent_name: trajectory.agent.name.clone(),
        model_name: trajectory.agent.model_name.clone(),
        num_steps: i64::try_from(trajectory.steps.len()).unwrap_or(i64::MAX),
        total_prompt_tokens: trajectory
            .final_metrics
            .as_ref()
            .and_then(|m| m.total_prompt_tokens)
            .map(|v| i64::try_from(v).unwrap_or(i64::MAX)),
        total_completion_tokens: trajectory
            .final_metrics
            .as_ref()
            .and_then(|m| m.total_completion_tokens)
            .map(|v| i64::try_from(v).unwrap_or(i64::MAX)),
        start_time: trajectory.steps.iter().find_map(|s| s.timestamp.clone()),
        end_time: last_activity(&trajectory),
        first_user_message,
        last_user_message,
        atif_json,
        project,
        source: session.source.clone(),
        is_subagent: session.is_subagent
            || (session.source == "codex" && codex::is_subagent(&events)),
        file_path,
        file_size,
        file_mtime_ns,
    };
    store.upsert_trajectory(&record)?;
    Ok(true)
}

/// Collected last activity includes turn content and tool events within a grouped step.
fn last_activity(trajectory: &agentsight_atif::AtifTrajectory) -> Option<String> {
    let mut latest = None;
    for step in &trajectory.steps {
        let issued = step.timestamp.as_deref().and_then(|raw| {
            chrono::DateTime::parse_from_rfc3339(raw)
                .ok()
                .map(|time| (time, raw))
        });
        let tool_times = step
            .tool_calls
            .iter()
            .flatten()
            .filter_map(|call| call.extra.as_ref())
            .flat_map(|extra| {
                ["start_timestamp", "result_timestamp"]
                    .into_iter()
                    .filter_map(|key| extra.get(key))
            });
        let end_time = step
            .extra
            .as_ref()
            .and_then(|extra| extra.get("end_timestamp"));
        let agent_activity = tool_times.chain(end_time).filter_map(|value| {
            if step.source != agentsight_atif::StepSource::Agent {
                return None;
            }
            let raw = value.as_str()?;
            let end = chrono::DateTime::parse_from_rfc3339(raw).ok()?;
            issued
                .is_none_or(|(start, _)| end >= start)
                .then_some((end, raw))
        });
        for (timestamp, raw) in issued.into_iter().chain(agent_activity) {
            if latest
                .as_ref()
                .is_none_or(|(previous, _)| timestamp > *previous)
            {
                latest = Some((timestamp, raw));
            }
        }
    }
    latest.map(|(_, raw)| raw.to_owned()).or_else(|| {
        // Keep the legacy fallback for documents without any parseable time.
        trajectory
            .steps
            .iter()
            .rev()
            .find_map(|step| step.timestamp.clone())
    })
}

/// Sleep up to `interval_secs` in 1s slices, checking `stop` before each sleep
/// and before returning (`interval_secs == 0` returns `stop`'s current value).
fn sleep_or_stop(stop: &AtomicBool, interval_secs: u64) -> bool {
    for _ in 0..interval_secs {
        if !stop.load(Ordering::SeqCst) {
            return false;
        }
        std::thread::sleep(Duration::from_secs(1));
    }
    stop.load(Ordering::SeqCst)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Arc;

    #[test]
    fn zero_interval_still_observes_shutdown() {
        assert!(!sleep_or_stop(&AtomicBool::new(false), 0));
        assert!(sleep_or_stop(&AtomicBool::new(true), 0));
    }

    #[test]
    fn stopped_collector_does_not_ingest_another_round() {
        let base = tmp_dir("already-stopped");
        let projects = base.join("projects");
        write_session(&projects);
        let store = Arc::new(TrajectoryStore::new_with_path(&base.join("t.db")).unwrap());
        let config = CollectorConfig {
            scan_interval_secs: 0,
            scan_dirs: Some(vec![projects]),
            maintenance: TrajectoryMaintenancePolicy {
                retention_days: 0,
                ..Default::default()
            },
        };
        run_collector_loop(store.clone(), &config, &AtomicBool::new(false));
        assert_eq!(store.count().unwrap(), 0);
    }

    const UUID_A: &str = "be0aa488-4e56-4604-bdf0-e12cc387392d";

    fn tmp_dir(tag: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(format!("traj-loop-{tag}-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&dir);
        std::fs::create_dir_all(&dir).unwrap();
        dir
    }

    fn write_session(projects: &std::path::Path) -> PathBuf {
        let proj = projects.join("-data-myapp");
        std::fs::create_dir_all(&proj).unwrap();
        let path = proj.join(format!("{UUID_A}.jsonl"));
        let content = concat!(
            "{\"type\":\"runtime-config\",\"sessionId\":\"abc-123\",\"model\":\"qwen-max\"}\n",
            "{\"type\":\"user\",\"cwd\":\"/data/myapp\",\"timestamp\":\"2026-07-25T10:00:00Z\",\"message\":{\"role\":\"user\",\"content\":\"hi\"}}\n",
            "{\"type\":\"assistant\",\"timestamp\":\"2026-07-25T10:00:02Z\",\"message\":{\"role\":\"assistant\",\"model\":\"qwen-max\",\"usage\":{\"input_tokens\":10,\"output_tokens\":5},\"content\":[{\"type\":\"text\",\"text\":\"hello\"}]}}\n",
        );
        std::fs::write(&path, content).unwrap();
        path
    }

    #[test]
    fn test_process_session_settles_when_one_session_has_two_paths() {
        // One session id discovered under two roots (e.g. a Codex rollout
        // under `.codex/sessions` and `.codex/archived_sessions`): the
        // session_id primary key keeps a single row whose file_path is
        // rewritten by whichever path ingests last. Both paths must still
        // settle — before the fix neither path's state matched on the next
        // round, so both files were fully re-read and re-upserted (churning
        // collected_at_ns) on every scan round.
        let base = tmp_dir("dual-path");
        let projects = base.join("projects");
        std::fs::create_dir_all(&projects).unwrap();
        let first = write_session(&projects);

        let archive = base.join("archived-sessions");
        std::fs::create_dir_all(&archive).unwrap();
        let second = archive.join(format!("{UUID_A}.jsonl"));
        std::fs::copy(&first, &second).unwrap();

        let discovered = |path: PathBuf| DiscoveredSession {
            path,
            project: "data-myapp".into(),
            session_id: UUID_A.into(),
            is_subagent: false,
            source: "qoder".into(),
        };
        let s1 = discovered(first);
        let s2 = discovered(second);

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        // Round 1: both paths are new and get ingested.
        assert!(process_session(&store, &s1, 0).unwrap());
        assert!(process_session(&store, &s2, 0).unwrap());
        assert_eq!(store.count().unwrap(), 1, "one row per session id");

        // Round 2: unchanged files on both paths are skipped.
        assert!(
            !process_session(&store, &s1, 0).unwrap(),
            "unchanged first path must not re-ingest"
        );
        assert!(
            !process_session(&store, &s2, 0).unwrap(),
            "unchanged second path must not re-ingest"
        );
        assert_eq!(store.count().unwrap(), 1);
    }

    #[test]
    fn test_process_session_re_admits_file_after_retention_widens() {
        // The retention pre-check used to persist `skipped_files` state,
        // indistinguishable from failed-conversion bookkeeping. When the
        // window was later widened, the stale row still matched the
        // unchanged size/mtime and the now-eligible file was never
        // ingested. The retention decision is recomputed by stat every
        // scan, so it must not leave state behind.
        let base = tmp_dir("retention-widen");
        let projects = base.join("projects");
        std::fs::create_dir_all(&projects).unwrap();
        let path = write_session(&projects);

        // Age the file beyond a one-day retention window.
        let aged = std::time::SystemTime::now() - Duration::from_secs(10 * 24 * 60 * 60);
        std::fs::File::options()
            .write(true)
            .open(&path)
            .unwrap()
            .set_modified(aged)
            .unwrap();

        let session = DiscoveredSession {
            path,
            project: "data-myapp".into(),
            session_id: UUID_A.into(),
            is_subagent: false,
            source: "qoder".into(),
        };
        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();

        // Expired: skipped by the pre-check before any conversion.
        assert!(!process_session(&store, &session, 1).unwrap());
        assert_eq!(store.count().unwrap(), 0);

        // Widened window (0 disables the pre-check): the unchanged file must
        // now be ingested instead of matching the retention skip's state.
        assert!(
            process_session(&store, &session, 0).unwrap(),
            "a widened retention window must re-admit the previously skipped file"
        );
        assert_eq!(store.count().unwrap(), 1);
    }

    #[test]
    fn test_scan_once_ingests_and_skips_unchanged() {
        let base = tmp_dir("scan");
        let projects = base.join("projects");
        std::fs::create_dir_all(&projects).unwrap();
        write_session(&projects);

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![projects.clone()]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };

        scan_once(&store, &config);
        assert_eq!(store.count().unwrap(), 1);

        let rec = store.get(UUID_A).unwrap().unwrap();
        // Derived columns must agree with the persisted ATIF document.
        let doc: serde_json::Value = serde_json::from_str(&rec.atif_json).unwrap();
        assert_eq!(doc["schema_version"], rec.schema_version);
        assert_eq!(doc["session_id"], rec.session_id);
        assert_eq!(doc["agent"]["model_name"], "qwen-max");
        assert_eq!(doc["steps"].as_array().unwrap().len() as i64, rec.num_steps);
        assert_eq!(rec.total_prompt_tokens, Some(10));
        assert_eq!(rec.start_time.as_deref(), Some("2026-07-25T10:00:00Z"));
        assert_eq!(rec.end_time.as_deref(), Some("2026-07-25T10:00:02Z"));
        // Qoder-private info lives in extra
        assert_eq!(doc["extra"]["cwd"], "/data/myapp");
        assert_eq!(doc["extra"]["project"], "data-myapp");

        // Second scan with unchanged file must not fail and keeps one row.
        scan_once(&store, &config);
        assert_eq!(store.count().unwrap(), 1);
    }

    #[test]
    fn test_scan_once_ingests_a_session_with_a_torn_utf8_tail() {
        let base = tmp_dir("torn-tail");
        let projects = base.join("projects");
        std::fs::create_dir_all(&projects).unwrap();
        let path = write_session(&projects);

        // An agent killed mid-write can leave a partial record whose last
        // bytes cut a multi-byte character in half, so the file is no longer
        // valid UTF-8.
        let mut bytes = std::fs::read(&path).unwrap();
        bytes.extend_from_slice(
            b"{\"type\":\"assistant\",\"message\":{\"role\":\"assistant\",\"content\":\"\xe4\xb8",
        );
        std::fs::write(&path, &bytes).unwrap();

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![projects]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };

        scan_once(&store, &config);

        // The truncated record is dropped, but the complete records before it
        // still ingest: one bad tail must not discard the whole session.
        assert_eq!(store.count().unwrap(), 1);
        let rec = store.get(UUID_A).unwrap().unwrap();
        let doc: serde_json::Value = serde_json::from_str(&rec.atif_json).unwrap();
        assert_eq!(doc["agent"]["model_name"], "qwen-max");
        assert_eq!(rec.total_prompt_tokens, Some(10));
        assert_eq!(rec.end_time.as_deref(), Some("2026-07-25T10:00:02Z"));
    }

    #[test]
    fn test_run_collector_loop_stops_on_flag() {
        let base = tmp_dir("loop");
        let projects = base.join("projects");
        std::fs::create_dir_all(&projects).unwrap();
        write_session(&projects);

        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![projects]),
            maintenance: TrajectoryMaintenancePolicy {
                retention_days: 1,
                max_db_size_mb: 1,
            },
        };
        let db_path = base.join("t.db");
        let store = Arc::new(TrajectoryStore::new_with_path(&db_path).unwrap());
        scan_once(&store, &config);
        rusqlite::Connection::open(&db_path)
            .unwrap()
            .execute("UPDATE collected_trajectories SET collected_at_ns = 1", [])
            .unwrap();
        let loop_store = Arc::clone(&store);
        let stop = Arc::new(AtomicBool::new(true));
        let stop_clone = Arc::clone(&stop);
        let config_clone = config.clone();
        let handle = std::thread::spawn(move || {
            run_collector_loop(loop_store, &config_clone, &stop_clone);
        });

        std::thread::sleep(Duration::from_millis(1500));
        stop.store(false, Ordering::SeqCst);
        handle.join().unwrap();

        // The caller-owned row remains even though its collection timestamp is
        // expired, proving the collector loop never runs lifecycle maintenance.
        assert_eq!(store.count().unwrap(), 1);
    }

    #[test]
    fn test_scan_once_skips_empty_steps_session() {
        let base = tmp_dir("empty-steps");
        let projects = base.join("projects");
        let proj = projects.join("-data-empty");
        std::fs::create_dir_all(&proj).unwrap();
        // JSONL with only metadata — no user/assistant events → 0 ATIF steps.
        std::fs::write(
            proj.join(format!("{UUID_A}.jsonl")),
            "{\"type\":\"runtime-config\",\"sessionId\":\"empty-1\",\"model\":\"test\"}\n{\"type\":\"session_meta\",\"foo\":\"bar\"}\n",
        )
        .unwrap();

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![projects]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };

        scan_once(&store, &config);
        assert_eq!(store.count().unwrap(), 0);
    }

    #[test]
    fn codex_web_only_turn_is_searchable() {
        let base = tmp_dir("codex-web");
        let sessions = base.join(".codex/sessions");
        std::fs::create_dir_all(&sessions).unwrap();
        let content = r#"{"type":"session_meta","payload":{"id":"demo","cwd":"/w/demo"}}
{"type":"event_msg","payload":{"type":"user_message","message":"find it"}}
{"type":"response_item","payload":{"type":"web_search_call","action":{"type":"open_page","url":"https://example.org"}}}
{"type":"response_item","payload":{"type":"web_search_call","action":{"type":"find_in_page","pattern":"installation"}}}
{"type":"response_item","payload":{"type":"web_search_call","status":"in_progress","id":"ws_partial"}}
"#;
        std::fs::write(sessions.join("rollout-demo.jsonl"), content).unwrap();
        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![sessions]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };
        scan_once(&store, &config);
        let rec = store.get("rollout-demo").unwrap().unwrap();
        // Recreate the old cache entry without touching the source file.
        let mut legacy = rec;
        legacy.file_size = !(content.len() as i64);
        legacy.atif_json = "{}".into();
        store.upsert_trajectory(&legacy).unwrap();
        scan_once(&store, &config);
        let rec = store.get("rollout-demo").unwrap().unwrap();
        assert_eq!(rec.file_mtime_ns, legacy.file_mtime_ns);
        assert_ne!(rec.file_size, legacy.file_size);
        assert_eq!(store.count().unwrap(), 1);
        let doc: serde_json::Value = serde_json::from_str(&rec.atif_json).unwrap();
        assert_eq!(doc["extra"]["assistant_message_count"], 1);
        let step = &doc["steps"][1];
        let calls = step["tool_calls"].as_array().unwrap();
        assert_eq!(calls.len(), 3);
        assert_eq!(calls[0]["arguments"]["type"], "open_page");
        assert_eq!(calls[1]["arguments"]["pattern"], "installation");
        assert_ne!(calls[0]["tool_call_id"], calls[1]["tool_call_id"]);
        assert_eq!(calls[2]["arguments"], serde_json::json!({}));
        assert!(step["observation"].is_null());
        let hits = store
            .scan_steps(&StepScanFilter {
                project: None,
                source: None,
                agent_name: None,
                session_id: None,
                categories: vec![agentsight_atif::StepCategory::ToolCall],
                limit: 10,
                context_radius: 0,
                max_scan: 10,
            })
            .unwrap()
            .hits;
        assert_eq!(hits.len(), 1);
        assert!(hits[0]
            .step
            .tool_names
            .iter()
            .any(|name| name == "web_search"));
    }

    #[test]
    fn test_scan_once_routes_codex_rollout() {
        let base = tmp_dir("codex-route");
        // Flat Codex layout: <root>/.codex/sessions/YYYY/MM/rollout-*.jsonl
        let sessions_root = base.join(".codex").join("sessions");
        let nested = sessions_root.join("2026").join("08");
        std::fs::create_dir_all(&nested).unwrap();
        let content = concat!(
            "{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-1\",\"cwd\":\"/w/demo-app\",\"cli_version\":\"0.146.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"hi\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hello\"}]}}\n",
        );
        std::fs::write(nested.join("rollout-c0ffee.jsonl"), content).unwrap();

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![sessions_root]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };

        scan_once(&store, &config);
        assert_eq!(store.count().unwrap(), 1);

        let rec = store.get("rollout-c0ffee").unwrap().unwrap();
        assert_eq!(rec.source, "codex");
        // Codex has no per-project directories: the project column must come
        // from the session cwd, not the "(default)" discovery placeholder.
        assert_eq!(rec.project, "demo-app");
        let doc: serde_json::Value = serde_json::from_str(&rec.atif_json).unwrap();
        assert_eq!(doc["agent"]["version"], "0.146.0");
        assert_eq!(doc["extra"]["cwd"], "/w/demo-app");
        assert_eq!(doc["steps"].as_array().unwrap().len(), 2);
        assert_eq!(rec.first_user_message.as_deref(), Some("hi"));
    }

    #[test]
    fn test_scan_once_routes_gemini_chat() {
        let base = tmp_dir("gemini-route");
        // Gemini CLI layout: <root>/<project>/chats/session-*.jsonl
        let root = base.join(".gemini").join("tmp");
        let project = root.join("demo-slug");
        let chats = project.join("chats");
        std::fs::create_dir_all(&chats).unwrap();
        std::fs::write(project.join(".project_root"), "/w/demo-app\n").unwrap();
        let content = concat!(
            "{\"sessionId\":\"s-1\",\"projectHash\":\"h1\",\"startTime\":\"2026-08-03T09:00:00.000Z\"}\n",
            "{\"id\":\"m1\",\"timestamp\":\"2026-08-03T09:00:01.000Z\",\"type\":\"user\",\"content\":\"hi\"}\n",
            "{\"id\":\"m2\",\"timestamp\":\"2026-08-03T09:00:02.000Z\",\"type\":\"gemini\",\"model\":\"gemini-2.5-pro\",\"content\":\"hello\",\"tokens\":{\"input\":10,\"output\":5,\"cached\":0,\"total\":15}}\n",
        );
        std::fs::write(
            chats.join("session-2026-08-03T09-00-ab12cd34.jsonl"),
            content,
        )
        .unwrap();

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![root]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };

        scan_once(&store, &config);
        assert_eq!(store.count().unwrap(), 1);

        // The discovered file stem is the row identity, mirroring the Codex path.
        let rec = store
            .get("session-2026-08-03T09-00-ab12cd34")
            .unwrap()
            .unwrap();
        assert_eq!(rec.source, "gemini-cli");
        // The `.project_root` marker names the project, not the registry slug.
        assert_eq!(rec.project, "demo-app");
        let doc: serde_json::Value = serde_json::from_str(&rec.atif_json).unwrap();
        assert_eq!(doc["agent"]["model_name"], "gemini-2.5-pro");
        assert_eq!(doc["extra"]["user_message_count"], 1);
        assert_eq!(doc["steps"].as_array().unwrap().len(), 2);
        assert_eq!(rec.first_user_message.as_deref(), Some("hi"));
        assert_eq!(rec.total_prompt_tokens, Some(10));
        assert_eq!(rec.total_completion_tokens, Some(5));
    }

    #[test]
    fn test_scan_once_routes_cline_task() {
        let base = tmp_dir("cline-route");
        let storage = base.join(".config/Code/User/globalStorage/saoudrizwan.claude-dev");
        let task = storage.join("tasks/task-123");
        std::fs::create_dir_all(&task).unwrap();
        std::fs::create_dir_all(storage.join("state")).unwrap();
        std::fs::write(
            storage.join("state/taskHistory.json"),
            serde_json::json!([{
                "id": "task-123",
                "cwdOnTaskInitialization": "/workspace/demo-app"
            }])
            .to_string(),
        )
        .unwrap();
        std::fs::write(
            task.join("api_conversation_history.json"),
            serde_json::json!([
                {"role":"user","content":[{"type":"text","text":"inspect auth"}]},
                {"role":"assistant","content":[{"type":"text","text":"done"}]}
            ])
            .to_string(),
        )
        .unwrap();
        std::fs::write(
            task.join("ui_messages.json"),
            serde_json::json!([
                // These UI records precede the first API user message.
                {"ts":1763071200000i64,"type":"say","say":"task","text":"inspect auth","conversationHistoryIndex":-1},
                {"ts":1763071201000i64,"type":"say","say":"api_req_started","text":"{\"tokensIn\":10,\"tokensOut\":5,\"cost\":0.01}","conversationHistoryIndex":-1}
            ])
            .to_string(),
        )
        .unwrap();

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![storage]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };
        scan_once(&store, &config);
        assert_eq!(store.count().unwrap(), 1);

        let rec = store.get("task-123").unwrap().unwrap();
        assert_eq!(rec.source, "cline");
        assert_eq!(rec.project, "demo-app");
        assert_eq!(rec.first_user_message.as_deref(), Some("inspect auth"));
        assert_eq!(rec.total_prompt_tokens, Some(10));
        assert_eq!(rec.total_completion_tokens, Some(5));
        let doc: serde_json::Value = serde_json::from_str(&rec.atif_json).unwrap();
        assert_eq!(doc["session_id"], "task-123");
        assert_eq!(doc["steps"].as_array().unwrap().len(), 2);
        let response = &doc["steps"][1];
        assert_eq!(response["source"], "agent");
        assert_eq!(response["message"], "done");
        assert_eq!(response["metrics"]["prompt_tokens"], 10);
        assert_eq!(response["metrics"]["completion_tokens"], 5);
        assert_eq!(response["timestamp"], "2025-11-13T22:00:01.000Z");
    }

    #[test]
    fn test_scan_once_reads_a_bom_prefixed_rollout() {
        let base = tmp_dir("codex-bom");
        // The same rollout the routing test ingests, with the byte-order mark
        // Windows tooling adds when a file is saved as "UTF-8 with BOM" or
        // copied through PowerShell. The mark lands on the first line only,
        // and for a Codex rollout that line is `session_meta` — the sole
        // source of the session cwd (the project column), the CLI version and
        // the session id.
        let sessions_root = base.join(".codex").join("sessions");
        let nested = sessions_root.join("2026").join("08");
        std::fs::create_dir_all(&nested).unwrap();
        let content = concat!(
            "\u{feff}{\"timestamp\":\"2026-08-03T09:00:00Z\",\"type\":\"session_meta\",\"payload\":{\"session_id\":\"s-1\",\"cwd\":\"/w/demo-app\",\"cli_version\":\"0.146.0\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:01Z\",\"type\":\"event_msg\",\"payload\":{\"type\":\"user_message\",\"message\":\"hi\"}}\n",
            "{\"timestamp\":\"2026-08-03T09:00:02Z\",\"type\":\"response_item\",\"payload\":{\"type\":\"message\",\"role\":\"assistant\",\"content\":[{\"type\":\"output_text\",\"text\":\"hello\"}]}}\n",
        );
        std::fs::write(nested.join("rollout-c0ffee.jsonl"), content).unwrap();

        let store = TrajectoryStore::new_with_path(&base.join("t.db")).unwrap();
        let config = CollectorConfig {
            scan_interval_secs: 1,
            scan_dirs: Some(vec![sessions_root]),
            maintenance: TrajectoryMaintenancePolicy::default(),
        };

        scan_once(&store, &config);
        assert_eq!(store.count().unwrap(), 1);

        let rec = store.get("rollout-c0ffee").unwrap().unwrap();
        let doc: serde_json::Value = serde_json::from_str(&rec.atif_json).unwrap();
        assert_eq!(
            rec.project, "demo-app",
            "the marked session_meta still carries the project"
        );
        assert_eq!(doc["agent"]["version"], "0.146.0");
        assert_eq!(doc["extra"]["cwd"], "/w/demo-app");
        assert_eq!(rec.first_user_message.as_deref(), Some("hi"));
    }
}
