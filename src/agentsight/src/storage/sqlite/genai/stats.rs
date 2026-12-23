//! Token usage statistics and time-series query methods for GenAI SQLite store.

use rusqlite::params;

use super::{GenAISqliteStore, billed_input_col};

// ─── Query result types ────────────────────────────────────────────────────────

/// One data-point in a token time-series response
#[derive(Debug, serde::Serialize)]
pub struct TimeseriesBucket {
    pub bucket_start_ns: i64,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub total_tokens: i64,
}

#[cfg(test)]
mod latency_tests {
    use super::{GenAISqliteStore, percentile, percentiles};
    use rusqlite::params;

    #[test]
    fn interpolates_latency_percentiles() {
        let values = vec![1.0, 2.0, 3.0, 4.0, 5.0];
        assert_eq!(percentile(&values, 50.0), Some(3.0));
        let summary = percentiles(vec![10.0, 20.0]).unwrap();
        assert_eq!(summary.p50, 15.0);
        assert_eq!(summary.p95, 19.5);
        assert!((summary.p99 - 19.9).abs() < 1e-12);
    }

    #[test]
    fn returns_none_for_empty_metric_samples() {
        assert!(percentiles(Vec::new()).is_none());
    }

    #[test]
    fn filters_latency_metrics_by_time_and_agent() {
        let path = std::env::temp_dir().join(format!(
            "agentsight_latency_metrics_{}.db",
            std::process::id()
        ));
        let _ = std::fs::remove_file(&path);
        let store =
            GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
                .unwrap();
        {
            let conn = store.conn.lock().unwrap();
            for (call_id, agent, start) in [
                ("a1", "agent-a", 100_i64),
                ("b1", "agent-b", 200),
                ("a2", "agent-a", 300),
            ] {
                conn.execute(
                    "INSERT INTO genai_events
                     (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                      first_output_timestamp_ns, output_tokens, is_sse, agent_name, event_json)
                     VALUES ('llm_call', 'complete', ?1, ?2, ?3, ?4, 10, 1, ?5, '{}')",
                    params![call_id, start, start + 30, start + 10, agent],
                )
                .unwrap();
            }
            conn.execute(
                "INSERT INTO genai_events
                 (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                  first_output_timestamp_ns, output_tokens, is_sse, agent_name, event_json)
                 VALUES ('llm_call', 'complete', 'zero', 400, 430, 410, 0, 1, 'agent-zero', '{}')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO genai_events
                 (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                  first_output_timestamp_ns, output_tokens, is_sse, process_name, event_json)
                 VALUES ('llm_call', 'complete', 'fallback-agent-call', 500, 550, 520, 10, 1,
                         'fallback-agent', '{}')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO genai_events
                 (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                  first_output_timestamp_ns, output_tokens, is_sse, agent_name, event_json)
                 VALUES ('llm_call', 'complete', 'invalid-ttft', 700, 710, 720, 10, 1,
                         'agent-invalid', '{}')",
                [],
            )
            .unwrap();
        }
        let result = store.get_latency_metrics(50, 250, Some("agent-a")).unwrap();
        assert_eq!(result.len(), 1);
        assert_eq!(result[0].agent_name.as_deref(), Some("agent-a"));
        assert_eq!(result[0].call_count, 1);
        assert_eq!(
            result[0].ttft_ms.as_ref().map(|value| value.p50),
            Some(0.00001)
        );
        let zero = store
            .get_latency_metrics(350, 450, Some("agent-zero"))
            .unwrap();
        assert_eq!(zero[0].streaming_call_count, 1);
        assert!(zero[0].tps_tokens_per_second.is_none());
        assert!(zero[0].tpot_ms_per_token.is_none());

        let fallback = store
            .get_latency_metrics(450, 600, Some("fallback-agent"))
            .unwrap();
        assert_eq!(fallback.len(), 1);
        assert_eq!(fallback[0].agent_name.as_deref(), Some("fallback-agent"));
        assert_eq!(
            fallback[0].ttft_ms.as_ref().map(|value| value.p50),
            Some(0.00002)
        );

        let invalid = store
            .get_latency_metrics(650, 750, Some("agent-invalid"))
            .unwrap();
        assert_eq!(invalid.len(), 1);
        assert!(invalid[0].ttft_ms.is_none());

        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn filters_latency_metrics_case_insensitively_and_combines_variants() {
        let path = std::env::temp_dir().join(format!(
            "agentsight_latency_case_insensitive_{}.db",
            std::process::id()
        ));
        let _ = std::fs::remove_file(&path);
        let store =
            GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
                .unwrap();
        {
            let conn = store.conn.lock().unwrap();
            for (call_id, agent, start, first, is_sse) in [
                ("upper", "Qoder", 100_i64, 110_i64, 1_i64),
                ("lower", "qoder", 200_i64, 220_i64, 0_i64),
            ] {
                conn.execute(
                    "INSERT INTO genai_events
                     (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                      first_output_timestamp_ns, output_tokens, is_sse, agent_name, event_json)
                     VALUES ('llm_call', 'complete', ?1, ?2, ?3, ?4, 10, ?5, ?6, '{}')",
                    params![call_id, start, start + 30, first, is_sse, agent],
                )
                .unwrap();
            }
        }

        for query_name in ["Qoder", "qoder"] {
            let summary = store
                .get_latency_metrics(50, 250, Some(query_name))
                .unwrap();
            assert_eq!(summary.len(), 1);
            assert_eq!(summary[0].agent_name.as_deref(), Some(query_name));
            assert_eq!(summary[0].call_count, 2);
            assert_eq!(summary[0].streaming_call_count, 1);
            let ttft_p50 = summary[0].ttft_ms.as_ref().unwrap().p50;
            assert!((ttft_p50 - 0.000015).abs() < 1e-12);
        }

        // The unfiltered view must agree: one agent, one summary.
        let all = store.get_latency_metrics(50, 250, None).unwrap();
        assert_eq!(all.len(), 1, "case variants split into {} rows", all.len());
        assert_eq!(all[0].call_count, 2);
        assert_eq!(all[0].streaming_call_count, 1);

        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn unfiltered_latency_metrics_match_sqlite_nocase_for_unicode_names() {
        let temp = tempfile::tempdir().unwrap();
        let path = temp.path().join("latency_unicode_case.db");
        let store =
            GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
                .unwrap();
        {
            let conn = store.conn.lock().unwrap();
            for (call_id, agent, start, ttft_ms) in [
                ("upper", "Ägent", 100_i64, 100_i64),
                ("lower", "ägent", 200_i64, 900_i64),
            ] {
                conn.execute(
                    "INSERT INTO genai_events
                     (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                      first_output_timestamp_ns, output_tokens, is_sse, agent_name, event_json)
                     VALUES ('llm_call', 'complete', ?1, ?2, ?3, ?4, 10, 1, ?5, '{}')",
                    params![
                        call_id,
                        start,
                        start + 2_000_000_000,
                        start + ttft_ms * 1_000_000,
                        agent
                    ],
                )
                .unwrap();
            }
        }

        for (agent, expected_ttft_ms) in [("Ägent", 100.0), ("ägent", 900.0)] {
            let filtered = store.get_latency_metrics(50, 300, Some(agent)).unwrap();
            assert_eq!(filtered.len(), 1);
            assert_eq!(filtered[0].call_count, 1);
            assert_eq!(
                filtered[0].ttft_ms.as_ref().map(|value| value.p50),
                Some(expected_ttft_ms)
            );
        }

        let all = store.get_latency_metrics(50, 300, None).unwrap();
        assert_eq!(all.len(), 2, "Unicode case variants must remain separate");
        assert_eq!(all[0].agent_name.as_deref(), Some("Ägent"));
        assert_eq!(all[0].call_count, 1);
        assert_eq!(all[0].ttft_ms.as_ref().map(|value| value.p50), Some(100.0));
        assert_eq!(all[1].agent_name.as_deref(), Some("ägent"));
        assert_eq!(all[1].call_count, 1);
        assert_eq!(all[1].ttft_ms.as_ref().map(|value| value.p50), Some(900.0));
    }

    #[test]
    fn streaming_call_count_uses_is_sse_when_ttft_is_missing() {
        let path = std::env::temp_dir().join(format!(
            "agentsight_streaming_count_{}.db",
            std::process::id()
        ));
        let _ = std::fs::remove_file(&path);
        let store =
            GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
                .unwrap();
        {
            let conn = store.conn.lock().unwrap();
            conn.execute(
                "INSERT INTO genai_events
                 (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                  first_output_timestamp_ns, output_tokens, is_sse, agent_name, event_json)
                 VALUES ('llm_call', 'complete', 'sse-null', 100, 200, NULL, NULL, 1,
                         'agent-count', '{}')",
                [],
            )
            .unwrap();
            conn.execute(
                "INSERT INTO genai_events
                 (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
                  first_output_timestamp_ns, output_tokens, is_sse, agent_name, event_json)
                 VALUES ('llm_call', 'complete', 'non-sse', 100, 200, NULL, NULL, 0,
                         'agent-count', '{}')",
                [],
            )
            .unwrap();
        }

        let summary = store
            .get_latency_metrics(0, 300, Some("agent-count"))
            .unwrap();
        assert_eq!(summary[0].call_count, 2);
        assert_eq!(summary[0].streaming_call_count, 1);
        drop(store);
        let _ = std::fs::remove_file(path);
    }
}

#[cfg(test)]
mod model_timeseries_tests {
    use super::GenAISqliteStore;
    use rusqlite::params;
    use std::path::PathBuf;

    fn temp_store(tag: &str) -> (GenAISqliteStore, PathBuf) {
        let path = std::env::temp_dir().join(format!(
            "agentsight_model_ts_{tag}_{}.db",
            std::process::id()
        ));
        let _ = std::fs::remove_file(&path);
        let store =
            GenAISqliteStore::new_with_path(&path, crate::config::PeriodicStoragePolicy::default())
                .unwrap();
        (store, path)
    }

    fn insert_call(
        store: &GenAISqliteStore,
        call_id: &str,
        start_ns: i64,
        model: Option<&str>,
        input_tokens: i64,
        output_tokens: i64,
        agent_name: &str,
    ) {
        let conn = store.conn.lock().unwrap();
        conn.execute(
            "INSERT INTO genai_events
             (event_type, status, call_id, start_timestamp_ns, end_timestamp_ns,
              provider, model, input_tokens, output_tokens, input_tokens_includes_cache,
              agent_name, event_json)
             VALUES ('llm_call', 'complete', ?1, ?2, ?3, 'openai', ?4, ?5, ?6, 1, ?7, '{}')",
            params![
                call_id,
                start_ns,
                start_ns + 10,
                model,
                input_tokens,
                output_tokens,
                agent_name,
            ],
        )
        .unwrap();
    }

    #[test]
    fn unifies_case_and_whitespace_variants_across_buckets() {
        let (store, path) = temp_store("cross_bucket_case");
        // 3 buckets over [1000, 4000): [1000,2000), [2000,3000), [3000,4000].
        insert_call(&store, "c1", 1100, Some("gpt-4o"), 100, 10, "agent-a");
        insert_call(&store, "c2", 2100, Some("GPT-4o"), 200, 20, "agent-a");
        insert_call(&store, "c3", 3100, Some(" \tgpt-4o\n "), 300, 30, "agent-a");
        insert_call(&store, "c4", 3200, Some("GPT-4O"), 400, 40, "agent-a");
        // A single-casing model must keep its original spelling intact.
        insert_call(
            &store,
            "c5",
            1200,
            Some("Claude-3.5-Sonnet"),
            50,
            5,
            "agent-a",
        );

        for filter in [None, Some("agent-a"), Some("AGENT-A")] {
            let rows = store.get_model_timeseries(1000, 4000, filter, 3).unwrap();
            let gpt_rows: Vec<_> = rows
                .iter()
                .filter(|row| row.model.eq_ignore_ascii_case("gpt-4o"))
                .collect();
            assert_eq!(
                gpt_rows.len(),
                3,
                "expected one merged row per bucket: {rows:?}"
            );
            let label = &gpt_rows[0].model;
            assert!(
                gpt_rows.iter().all(|row| &row.model == label),
                "all buckets for the same model must share one canonical label: {gpt_rows:?}"
            );
            assert_eq!(
                label, "GPT-4O",
                "global MIN spelling must win deterministically"
            );
            assert_eq!(gpt_rows[0].total_tokens, 110);
            assert_eq!(gpt_rows[1].total_tokens, 220);
            assert_eq!(gpt_rows[2].total_tokens, 770);

            let claude_rows: Vec<_> = rows
                .iter()
                .filter(|row| row.model == "Claude-3.5-Sonnet")
                .collect();
            assert_eq!(claude_rows.len(), 1);
            assert_eq!(claude_rows[0].total_tokens, 55);
        }

        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn collapses_null_blank_whitespace_and_unknown_cases_into_unknown() {
        let (store, path) = temp_store("blank_unknown");
        // Bucket 0: NULL + "" + " \t\n " + "UNKNOWN"
        insert_call(&store, "u1", 100, None, 10, 1, "agent-u");
        insert_call(&store, "u2", 120, Some(""), 20, 2, "agent-u");
        insert_call(&store, "u3", 140, Some(" \t\r\n "), 30, 3, "agent-u");
        insert_call(&store, "u4", 160, Some("UNKNOWN"), 40, 4, "agent-u");
        // Bucket 1: literal "Unknown" with padding
        insert_call(&store, "u5", 600, Some("  Unknown  "), 50, 5, "agent-u");

        for filter in [None, Some("agent-u")] {
            let rows = store.get_model_timeseries(100, 1100, filter, 2).unwrap();
            assert_eq!(
                rows.len(),
                2,
                "NULL, empty, whitespace, and UNKNOWN must collapse per bucket: {rows:?}"
            );
            assert_eq!(rows[0].model, "unknown");
            assert_eq!(rows[0].total_tokens, 110);
            assert_eq!(rows[1].model, "unknown");
            assert_eq!(rows[1].total_tokens, 55);
        }

        drop(store);
        let _ = std::fs::remove_file(path);
    }

    #[test]
    fn embedded_nul_models_use_consistent_grouping_within_and_across_buckets() {
        let (store, path) = temp_store("embedded_nul");
        // Bucket 0: foo\0a + FOO\0a (must merge) and FOO\0b (must stay distinct).
        insert_call(&store, "n1", 100, Some("foo\0a"), 10, 0, "agent-n");
        insert_call(&store, "n2", 110, Some("FOO\0a"), 20, 0, "agent-n");
        insert_call(&store, "n3", 120, Some("FOO\0b"), 30, 0, "agent-n");
        // Bucket 1: foo\0a (must match bucket 0's canonical label) and foo\0b (matches FOO\0b).
        insert_call(&store, "n4", 600, Some("foo\0a"), 40, 0, "agent-n");
        insert_call(&store, "n5", 610, Some("foo\0b"), 50, 0, "agent-n");

        let rows = store.get_model_timeseries(100, 1100, None, 2).unwrap();
        assert_eq!(
            rows.len(),
            4,
            "two distinct NUL-suffixed series across 2 buckets: {rows:?}"
        );
        assert_eq!(rows[0].model, "FOO\0a");
        assert_eq!(rows[0].total_tokens, 30);
        assert_eq!(rows[1].model, "FOO\0b");
        assert_eq!(rows[1].total_tokens, 30);
        assert_eq!(rows[2].model, "FOO\0a");
        assert_eq!(rows[2].total_tokens, 40);
        assert_eq!(rows[3].model, "FOO\0b");
        assert_eq!(rows[3].total_tokens, 50);

        drop(store);
        let _ = std::fs::remove_file(path);
    }
}

/// One data-point in a per-model token time-series response
#[derive(Debug, serde::Serialize)]
pub struct ModelTimeseriesBucket {
    pub bucket_start_ns: i64,
    pub model: String,
    pub total_tokens: i64,
}

/// Per-agent token usage summary (all-time aggregation)
#[derive(Debug, serde::Serialize)]
pub struct AgentTokenSummary {
    pub agent_name: String,
    pub input_tokens: i64,
    pub output_tokens: i64,
    pub total_tokens: i64,
    pub request_count: i64,
}

/// Per-agent activity aggregated from recorded LLM calls.
#[derive(Debug, Clone, serde::Serialize)]
pub struct AgentActivitySummary {
    /// Canonical display name observed in stored events, falling back to the process name.
    pub agent_name: String,
    /// Most recent call start or completion timestamp in nanoseconds.
    pub last_seen_ns: i64,
    /// Number of recorded LLM calls.
    pub total_calls: i64,
    /// Input, output, and cache tokens across all calls.
    pub total_tokens: i64,
}

/// Percentiles for one latency or throughput metric.
#[derive(Debug, serde::Serialize)]
pub struct MetricPercentiles {
    pub p50: f64,
    pub p95: f64,
    pub p99: f64,
}

/// Aggregated LLM latency metrics for one agent or the requested filter.
#[derive(Debug, serde::Serialize)]
pub struct LatencyMetricsSummary {
    pub agent_name: Option<String>,
    pub call_count: usize,
    pub streaming_call_count: usize,
    pub ttft_ms: Option<MetricPercentiles>,
    pub tps_tokens_per_second: Option<MetricPercentiles>,
    pub tpot_ms_per_token: Option<MetricPercentiles>,
    pub e2e_latency_ms: Option<MetricPercentiles>,
}

#[derive(Debug)]
struct CallMetrics {
    agent_name: Option<String>,
    is_sse: bool,
    latency: CallLatency,
}

/// Latency and throughput of one recorded call.
///
/// Produced by [`call_latency`] alone, so the agent-grouped latency view, the
/// pid/session-grouped `top` rows and cache diagnosis cannot drift apart.
#[derive(Debug, Default)]
pub(super) struct CallLatency {
    pub(super) ttft_ms: Option<f64>,
    tps_tokens_per_second: Option<f64>,
    tpot_ms_per_token: Option<f64>,
    pub(super) e2e_latency_ms: Option<f64>,
}

/// Derives TTFT / TPS / TPOT / end-to-end latency for one recorded call.
///
/// A sample is left `None` rather than reported when its timestamps are
/// inconsistent (first token before the call started, or an end at or before
/// the first token); TPS and TPOT additionally need positive `output_tokens`.
pub(super) fn call_latency(
    start: i64,
    end: Option<i64>,
    first: Option<i64>,
    output_tokens: Option<i64>,
) -> CallLatency {
    let e2e_ns = end.filter(|end| *end > start).map(|end| end - start);
    let stream_ns = match (first, end) {
        (Some(first), Some(end)) if first >= start && end > first => Some(end - first),
        _ => None,
    };
    let tokens = output_tokens.filter(|tokens| *tokens > 0);
    CallLatency {
        ttft_ms: first
            .filter(|first| {
                *first >= start && (end.is_none() || end.is_some_and(|end| *first <= end))
            })
            .map(|first| (first - start) as f64 / 1_000_000.0),
        // By #2339 convention, TPS/TPOT use total output_tokens N; do not use N - 1.
        tps_tokens_per_second: stream_ns
            .zip(tokens)
            .map(|(duration, tokens)| tokens as f64 * 1_000_000_000.0 / duration as f64),
        tpot_ms_per_token: stream_ns
            .zip(tokens)
            .map(|(duration, tokens)| duration as f64 / 1_000_000.0 / tokens as f64),
        e2e_latency_ms: e2e_ns.map(|duration| duration as f64 / 1_000_000.0),
    }
}

/// Percentile summaries of every metric over one group of calls.
struct LatencyPercentiles {
    ttft_ms: Option<MetricPercentiles>,
    tps_tokens_per_second: Option<MetricPercentiles>,
    tpot_ms_per_token: Option<MetricPercentiles>,
    e2e_latency_ms: Option<MetricPercentiles>,
}

fn latency_percentiles(latencies: &[CallLatency]) -> LatencyPercentiles {
    LatencyPercentiles {
        ttft_ms: percentiles(latencies.iter().filter_map(|call| call.ttft_ms).collect()),
        tps_tokens_per_second: percentiles(
            latencies
                .iter()
                .filter_map(|call| call.tps_tokens_per_second)
                .collect(),
        ),
        tpot_ms_per_token: percentiles(
            latencies
                .iter()
                .filter_map(|call| call.tpot_ms_per_token)
                .collect(),
        ),
        e2e_latency_ms: percentiles(
            latencies
                .iter()
                .filter_map(|call| call.e2e_latency_ms)
                .collect(),
        ),
    }
}

fn percentile(sorted: &[f64], pct: f64) -> Option<f64> {
    if sorted.is_empty() {
        return None;
    }
    let position = (pct / 100.0) * (sorted.len() - 1) as f64;
    let lower = position.floor() as usize;
    let upper = position.ceil() as usize;
    let fraction = position - lower as f64;
    Some(sorted[lower] * (1.0 - fraction) + sorted[upper] * fraction)
}

/// Interpolated p50/p95/p99 of `values`; `None` when there are no samples.
pub(crate) fn percentiles(mut values: Vec<f64>) -> Option<MetricPercentiles> {
    values.sort_by(f64::total_cmp);
    Some(MetricPercentiles {
        p50: percentile(&values, 50.0)?,
        p95: percentile(&values, 95.0)?,
        p99: percentile(&values, 99.0)?,
    })
}

impl GenAISqliteStore {
    /// Returns percentile latency metrics grouped by agent.
    pub fn get_latency_metrics(
        &self,
        start_ns: i64,
        end_ns: i64,
        agent_name: Option<&str>,
    ) -> Result<Vec<LatencyMetricsSummary>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let sql = if agent_name.is_some() {
            "SELECT ?3 AS agent_name,
                    start_timestamp_ns, end_timestamp_ns,
                    first_output_timestamp_ns, output_tokens, is_sse
             FROM genai_events
             WHERE event_type = 'llm_call' AND status = 'complete'
               AND start_timestamp_ns BETWEEN ?1 AND ?2
               AND COALESCE(NULLIF(TRIM(agent_name), ''), NULLIF(TRIM(process_name), '')) COLLATE NOCASE = ?3 COLLATE NOCASE"
        } else {
            "SELECT COALESCE(NULLIF(TRIM(agent_name), ''), NULLIF(TRIM(process_name), '')) AS agent_name,
                    start_timestamp_ns, end_timestamp_ns,
                    first_output_timestamp_ns, output_tokens, is_sse
             FROM genai_events
             WHERE event_type = 'llm_call' AND status = 'complete'
               AND start_timestamp_ns BETWEEN ?1 AND ?2"
        };
        let mut stmt = conn.prepare(sql)?;
        let map_row = |row: &rusqlite::Row<'_>| -> rusqlite::Result<CallMetrics> {
            let start: i64 = row.get(1)?;
            let end: Option<i64> = row.get(2)?;
            let first: Option<i64> = row.get(3)?;
            let output_tokens: Option<i64> = row.get(4)?;
            let is_sse: Option<i64> = row.get(5)?;
            Ok(CallMetrics {
                agent_name: row.get(0)?,
                is_sse: is_sse == Some(1),
                latency: call_latency(start, end, first, output_tokens),
            })
        };
        let calls = if let Some(name) = agent_name {
            stmt.query_map(params![start_ns, end_ns, name], map_row)?
                .collect::<Result<Vec<_>, _>>()?
        } else {
            stmt.query_map(params![start_ns, end_ns], map_row)?
                .collect::<Result<Vec<_>, _>>()?
        };

        // Match SQLite's ASCII-only NOCASE behavior so filtered and unfiltered
        // views group the same names. The first name seen labels the group.
        type AgentGroup = (Option<String>, usize, Vec<CallLatency>);
        let mut grouped: std::collections::BTreeMap<Option<String>, AgentGroup> =
            std::collections::BTreeMap::new();
        for call in calls {
            let key = call
                .agent_name
                .as_deref()
                .map(|name| name.to_ascii_lowercase());
            let group = grouped
                .entry(key)
                .or_insert_with(|| (call.agent_name.clone(), 0, Vec::new()));
            group.1 += usize::from(call.is_sse);
            group.2.push(call.latency);
        }
        Ok(grouped
            .into_iter()
            .map(|(_, (agent_name, streaming_call_count, latencies))| {
                let call_count = latencies.len();
                let percentiles = latency_percentiles(&latencies);
                LatencyMetricsSummary {
                    agent_name,
                    call_count,
                    streaming_call_count,
                    ttft_ms: percentiles.ttft_ms,
                    tps_tokens_per_second: percentiles.tps_tokens_per_second,
                    tpot_ms_per_token: percentiles.tpot_ms_per_token,
                    e2e_latency_ms: percentiles.e2e_latency_ms,
                }
            })
            .collect())
    }

    /// One bucket in a token time-series query.
    pub fn get_token_timeseries(
        &self,
        start_ns: i64,
        end_ns: i64,
        agent_name: Option<&str>,
        bucket_count: u32,
    ) -> Result<Vec<TimeseriesBucket>, Box<dyn std::error::Error>> {
        let bucket_count = bucket_count.max(1);
        let range_ns = end_ns.saturating_sub(start_ns).max(1);
        // SQLite evaluates x/0 as NULL, which would collapse every row into
        // one NULL bucket and make bucket_start_ns unreadable as an integer.
        // Round the width UP: floor division lets the last bucket index reach
        // range_ns / bucket_ns >= bucket_count (up to ~2x when the span is
        // just under twice the requested count), so callers got more buckets
        // than they asked for. With ceil, every index stays < bucket_count —
        // except when the range is an exact multiple of the count: the width
        // is then exact, and the inclusive BETWEEN puts a row at end_ns in
        // index == bucket_count, a phantom bucket starting at end_ns itself.
        // Clamp the index in SQL so that row merges into the last bucket.
        let bucket_ns = range_ns.saturating_add(bucket_count as i64 - 1) / bucket_count as i64;
        let bucket_ns = bucket_ns.max(1);

        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());

        // Build query with optional agent_name filter
        let sql: &str = if agent_name.is_some() {
            concat!(
                "SELECT
                MIN((start_timestamp_ns - ?1) / ?3, ?5 - 1)            AS bucket_idx,
                ?1 + MIN((start_timestamp_ns - ?1) / ?3, ?5 - 1) * ?3  AS bucket_start_ns,
                COALESCE(SUM(",
                billed_input_col!(),
                "), 0)                AS input_tokens,
                COALESCE(SUM(output_tokens), 0)           AS output_tokens,
                COALESCE(SUM(COALESCE((",
                billed_input_col!(),
                "), 0) + COALESCE(output_tokens, 0)), 0) AS total_tokens
             FROM genai_events
             WHERE event_type = 'llm_call'
               AND start_timestamp_ns BETWEEN ?1 AND ?2
               AND COALESCE(NULLIF(TRIM(agent_name), ''), NULLIF(TRIM(process_name), '')) COLLATE NOCASE = ?4 COLLATE NOCASE
             GROUP BY bucket_idx
             ORDER BY bucket_idx ASC"
            )
        } else {
            concat!(
                "SELECT
                MIN((start_timestamp_ns - ?1) / ?3, ?4 - 1)            AS bucket_idx,
                ?1 + MIN((start_timestamp_ns - ?1) / ?3, ?4 - 1) * ?3  AS bucket_start_ns,
                COALESCE(SUM(",
                billed_input_col!(),
                "), 0)                AS input_tokens,
                COALESCE(SUM(output_tokens), 0)           AS output_tokens,
                COALESCE(SUM(COALESCE((",
                billed_input_col!(),
                "), 0) + COALESCE(output_tokens, 0)), 0) AS total_tokens
             FROM genai_events
             WHERE event_type = 'llm_call'
               AND start_timestamp_ns BETWEEN ?1 AND ?2
             GROUP BY bucket_idx
             ORDER BY bucket_idx ASC"
            )
        };

        let rows: Vec<TimeseriesBucket> = if let Some(name) = agent_name {
            let mut stmt = conn.prepare(sql)?;
            stmt.query_map(
                params![start_ns, end_ns, bucket_ns, name, bucket_count as i64],
                |row| {
                    Ok(TimeseriesBucket {
                        bucket_start_ns: row.get(1)?,
                        input_tokens: row.get(2)?,
                        output_tokens: row.get(3)?,
                        total_tokens: row.get(4)?,
                    })
                },
            )?
            .collect::<Result<Vec<_>, _>>()?
        } else {
            let mut stmt = conn.prepare(sql)?;
            stmt.query_map(
                params![start_ns, end_ns, bucket_ns, bucket_count as i64],
                |row| {
                    Ok(TimeseriesBucket {
                        bucket_start_ns: row.get(1)?,
                        input_tokens: row.get(2)?,
                        output_tokens: row.get(3)?,
                        total_tokens: row.get(4)?,
                    })
                },
            )?
            .collect::<Result<Vec<_>, _>>()?
        };

        Ok(rows)
    }

    /// Model-level token breakdown time-series.
    pub fn get_model_timeseries(
        &self,
        start_ns: i64,
        end_ns: i64,
        agent_name: Option<&str>,
        bucket_count: u32,
    ) -> Result<Vec<ModelTimeseriesBucket>, Box<dyn std::error::Error>> {
        let bucket_count = bucket_count.max(1);
        let range_ns = end_ns.saturating_sub(start_ns).max(1);
        // SQLite evaluates x/0 as NULL, which would collapse every row into
        // one NULL bucket and make bucket_start_ns unreadable as an integer.
        // Round the width UP: floor division lets the last bucket index reach
        // range_ns / bucket_ns >= bucket_count (up to ~2x when the span is
        // just under twice the requested count), so callers got more buckets
        // than they asked for. With ceil, every index stays < bucket_count —
        // except when the range is an exact multiple of the count: the width
        // is then exact, and the inclusive BETWEEN puts a row at end_ns in
        // index == bucket_count, a phantom bucket starting at end_ns itself.
        // Clamp the index in SQL so that row merges into the last bucket.
        let bucket_ns = range_ns.saturating_add(bucket_count as i64 - 1) / bucket_count as i64;
        let bucket_ns = bucket_ns.max(1);

        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());

        // Group on the *labelled*, trimmed model, not the raw column: a NULL,
        // empty, or whitespace-only model and the literal `'unknown'` (in any
        // case) are the same series to every consumer (the dashboard keys the
        // rows by this label and overwrites on collision), and whitespace-padded
        // or case-variant spellings ("gpt-4o" / "GPT-4o" / " gpt-4o ") must
        // stay one series both within a bucket and across buckets. Grouping
        // per `(bucket_idx, model COLLATE NOCASE)` alone still let bucket 0 emit
        // `"GPT-4o"` while bucket 1 emitted `"gpt-4o"`, splitting one model into
        // two dashboard lines. Canonicalize each case-insensitive group across
        // the full query window using the stable `MIN` spelling (and lowercase
        // `'unknown'` for any case of unknown).
        let sql: &str = if agent_name.is_some() {
            concat!(
                "WITH bucketed AS (
                 SELECT
                     MIN((start_timestamp_ns - ?1) / ?3, ?5 - 1)            AS bucket_idx,
                     ?1 + MIN((start_timestamp_ns - ?1) / ?3, ?5 - 1) * ?3  AS bucket_start_ns,
                     LOWER(COALESCE(NULLIF(TRIM(model, char(9, 10, 13, 32)), ''), 'unknown')) AS model_key,
                     MIN(COALESCE(NULLIF(TRIM(model, char(9, 10, 13, 32)), ''), 'unknown'))   AS model,
                     COALESCE(SUM(COALESCE((",
                billed_input_col!(),
                "), 0) + COALESCE(output_tokens, 0)), 0) AS total_tokens
                  FROM genai_events
                  WHERE event_type = 'llm_call'
                    AND start_timestamp_ns BETWEEN ?1 AND ?2
                    AND COALESCE(NULLIF(TRIM(agent_name), ''), NULLIF(TRIM(process_name), '')) COLLATE NOCASE = ?4 COLLATE NOCASE
                  GROUP BY bucket_idx, LOWER(COALESCE(NULLIF(TRIM(model, char(9, 10, 13, 32)), ''), 'unknown'))
                 ),
                 canonical AS (
                 SELECT
                     model_key,
                     CASE
                         WHEN model_key = 'unknown' THEN 'unknown'
                         ELSE MIN(model)
                     END AS canonical_model
                  FROM bucketed
                  GROUP BY model_key
                 )
                 SELECT b.bucket_idx, b.bucket_start_ns, c.canonical_model AS model, b.total_tokens
                 FROM bucketed b
                 JOIN canonical c ON b.model_key = c.model_key
                 ORDER BY b.bucket_idx ASC, c.canonical_model ASC"
            )
        } else {
            concat!(
                "WITH bucketed AS (
                 SELECT
                     MIN((start_timestamp_ns - ?1) / ?3, ?4 - 1)            AS bucket_idx,
                     ?1 + MIN((start_timestamp_ns - ?1) / ?3, ?4 - 1) * ?3  AS bucket_start_ns,
                     LOWER(COALESCE(NULLIF(TRIM(model, char(9, 10, 13, 32)), ''), 'unknown')) AS model_key,
                     MIN(COALESCE(NULLIF(TRIM(model, char(9, 10, 13, 32)), ''), 'unknown'))   AS model,
                     COALESCE(SUM(COALESCE((",
                billed_input_col!(),
                "), 0) + COALESCE(output_tokens, 0)), 0) AS total_tokens
                  FROM genai_events
                  WHERE event_type = 'llm_call'
                    AND start_timestamp_ns BETWEEN ?1 AND ?2
                  GROUP BY bucket_idx, LOWER(COALESCE(NULLIF(TRIM(model, char(9, 10, 13, 32)), ''), 'unknown'))
                 ),
                 canonical AS (
                 SELECT
                     model_key,
                     CASE
                         WHEN model_key = 'unknown' THEN 'unknown'
                         ELSE MIN(model)
                     END AS canonical_model
                  FROM bucketed
                  GROUP BY model_key
                 )
                 SELECT b.bucket_idx, b.bucket_start_ns, c.canonical_model AS model, b.total_tokens
                 FROM bucketed b
                 JOIN canonical c ON b.model_key = c.model_key
                 ORDER BY b.bucket_idx ASC, c.canonical_model ASC"
            )
        };

        let rows: Vec<ModelTimeseriesBucket> = if let Some(name) = agent_name {
            let mut stmt = conn.prepare(sql)?;
            stmt.query_map(
                params![start_ns, end_ns, bucket_ns, name, bucket_count as i64],
                |row| {
                    Ok(ModelTimeseriesBucket {
                        bucket_start_ns: row.get(1)?,
                        model: row.get(2)?,
                        total_tokens: row.get(3)?,
                    })
                },
            )?
            .collect::<Result<Vec<_>, _>>()?
        } else {
            let mut stmt = conn.prepare(sql)?;
            stmt.query_map(
                params![start_ns, end_ns, bucket_ns, bucket_count as i64],
                |row| {
                    Ok(ModelTimeseriesBucket {
                        bucket_start_ns: row.get(1)?,
                        model: row.get(2)?,
                        total_tokens: row.get(3)?,
                    })
                },
            )?
            .collect::<Result<Vec<_>, _>>()?
        };

        Ok(rows)
    }

    /// Returns all historical LLM activity grouped by Agent or process name.
    pub fn list_agent_activity_summaries(
        &self,
    ) -> Result<Vec<AgentActivitySummary>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let mut stmt = conn.prepare(concat!(
            "SELECT MIN(COALESCE(NULLIF(TRIM(agent_name), ''),
                                NULLIF(TRIM(process_name), ''))) AS display_name,
                    MAX(CASE WHEN end_timestamp_ns IS NOT NULL AND end_timestamp_ns > 0
                             THEN end_timestamp_ns ELSE start_timestamp_ns END) AS last_seen_ns,
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(COALESCE(",
            billed_input_col!(),
            ", 0)
                               + COALESCE(output_tokens, 0)), 0) AS total_tokens
             FROM genai_events
             WHERE event_type = 'llm_call'
               AND COALESCE(NULLIF(TRIM(agent_name), ''),
                            NULLIF(TRIM(process_name), '')) IS NOT NULL
             GROUP BY COALESCE(NULLIF(TRIM(agent_name), ''),
                               NULLIF(TRIM(process_name), '')) COLLATE NOCASE
             ORDER BY last_seen_ns DESC, display_name ASC"
        ))?;
        let rows = stmt.query_map([], |row| {
            Ok(AgentActivitySummary {
                agent_name: row.get(0)?,
                last_seen_ns: row.get(1)?,
                total_calls: row.get(2)?,
                total_tokens: row.get(3)?,
            })
        })?;
        rows.collect::<Result<Vec<_>, _>>().map_err(Into::into)
    }

    /// Return per-agent token usage aggregated over all recorded history.
    ///
    /// Groups by `COALESCE(NULLIF(TRIM(agent_name), ''), NULLIF(TRIM(process_name), ''), 'unknown') COLLATE NOCASE`
    /// so that every LLM call is attributed to some label even when `agent_name`
    /// is NULL or blank, and case variants of one agent stay a single series —
    /// the same rule `list_agent_activity_summaries` and the latency metrics use. The
    /// reported label is the group's `MIN` for a stable spelling.
    pub fn get_agent_token_summary(
        &self,
    ) -> Result<Vec<AgentTokenSummary>, Box<dyn std::error::Error>> {
        let conn = self.conn.lock().unwrap_or_else(|e| e.into_inner());
        let mut stmt = conn.prepare(concat!(
            "SELECT MIN(COALESCE(NULLIF(TRIM(agent_name), ''), NULLIF(TRIM(process_name), ''), 'unknown')) AS agent,
                    COALESCE(SUM(",
            billed_input_col!(),
            "), 0)      AS input_tokens,
                    COALESCE(SUM(output_tokens), 0) AS output_tokens,
                    COALESCE(SUM(COALESCE((",
            billed_input_col!(),
            "), 0) + COALESCE(output_tokens, 0)), 0) AS total_tokens,
                    COUNT(*)                        AS request_count
             FROM genai_events
             WHERE event_type = 'llm_call'
             GROUP BY COALESCE(NULLIF(TRIM(agent_name), ''), NULLIF(TRIM(process_name), ''), 'unknown') COLLATE NOCASE
             ORDER BY total_tokens DESC"
        ))?;
        let rows = stmt.query_map([], |row| {
            Ok(AgentTokenSummary {
                agent_name: row.get(0)?,
                input_tokens: row.get(1)?,
                output_tokens: row.get(2)?,
                total_tokens: row.get(3)?,
                request_count: row.get(4)?,
            })
        })?;
        let mut result = Vec::new();
        for row in rows {
            result.push(row?);
        }
        Ok(result)
    }
}
