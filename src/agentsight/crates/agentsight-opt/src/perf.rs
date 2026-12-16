//! Performance analyzer — pure computation + LLM bottleneck identification.
//!
//! Pure computation: walks ATIF agent steps, derives the wall-clock split
//! (model / tool / idle) from the step timing model (see [`crate::atif`]),
//! top-N slowest calls, and idle gaps. Also extracts structured perf-issue
//! candidates for the LLM to judge.
//!
//! LLM layer (`llm` module): sends candidates to the LLM for bottleneck
//! judgment, then joins verdicts back to produce the final PerfReport.

pub mod llm;
mod prompts;

use anyhow::Result;

use crate::atif::AtifTrajectory;
use crate::trace::{busy_window_secs, collect_tool_calls_with, tool_busy_secs, tool_window_secs};
use crate::types::{CacheTurn, IdleGap, PerfCandidateSet, PerfStats, ToolAggStats, ToolCallRecord};

/// Default threshold (seconds) for detecting idle gaps between turns.
const IDLE_GAP_THRESHOLD_SECS: f64 = 60.0;

/// Number of top slowest calls to include in the report.
const TOP_SLOW_COUNT: usize = 10;

/// Maximum characters for command summary truncation (UTF-8 safe).
const CMD_TRUNCATE_CHARS: usize = 200;

// ── Idle detection thresholds ──
/// Fragmented-idle window: gaps between these bounds (below the >60s idle line).
const FRAG_GAP_MIN_SECS: f64 = 3.0;

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/// Compute performance statistics from an ATIF trajectory.
pub fn compute_stats(trajectory: &AtifTrajectory) -> Result<PerfStats> {
    let origin = trajectory.origin_ts();

    let tool_calls = collect_tool_calls_with(trajectory, CMD_TRUNCATE_CHARS);

    let wall_secs = trajectory
        .last_ts()
        .zip(origin)
        .map(|(t, origin)| (t - origin).as_seconds_f64())
        .unwrap_or(0.0);

    let tool_secs = tool_busy_secs(trajectory);
    let model_secs = compute_model_turn_durations(trajectory).0;
    let idle_secs = (wall_secs - tool_secs - model_secs).max(0.0);
    let tool_count = tool_calls.len();

    // Top N slowest.
    let mut sorted_by_dur = tool_calls.clone();
    sorted_by_dur.sort_by(|a, b| {
        b.dur
            .partial_cmp(&a.dur)
            .unwrap_or(std::cmp::Ordering::Equal)
    });
    let top_slow: Vec<ToolCallRecord> = sorted_by_dur.into_iter().take(TOP_SLOW_COUNT).collect();

    // Idle gaps: true user idle periods (agent text output → next user step).
    // Detect all gaps >= FRAG_GAP_MIN_SECS, then split into long (>60s) and fragmented (3-60s).
    let all_user_idle = detect_idle_gaps(trajectory, FRAG_GAP_MIN_SECS);
    let idle_gaps: Vec<IdleGap> = all_user_idle
        .iter()
        .filter(|g| g.dur > IDLE_GAP_THRESHOLD_SECS)
        .cloned()
        .collect();
    let frag_idle_secs: f64 = all_user_idle
        .iter()
        .filter(|g| g.dur >= FRAG_GAP_MIN_SECS && g.dur <= IDLE_GAP_THRESHOLD_SECS)
        .map(|g| g.dur)
        .sum();

    Ok(PerfStats {
        wall_secs,
        tool_secs,
        model_secs,
        idle_secs,
        tool_count,
        tool_calls,
        top_slow,
        idle_gaps,
        frag_idle_secs,
    })
}

// ---------------------------------------------------------------------------
// Internal helpers
// ---------------------------------------------------------------------------

/// Per-step model inference durations.
///
/// Preferred: `end − start` per agent step (`extra.start_timestamp`).
/// Fallback when start is unrecorded: interval from the previous step's
/// timestamp to this step's end (mirrors the trigger → response measurement)
/// — except when the previous agent step issued tool calls and no user step
/// intervenes: that interval is the tool window `tool_window_secs` books for
/// those calls (it falls back to this step's end under the same
/// missing-start condition), so claiming it as model time too double-books
/// the same wall-clock second and the model/tool/idle split leaves its
/// 0..wall domain (observed: tool+model = 2× wall on start-less traces).
/// When all of that previous step's tool completions are recorded, inference
/// can resume after both the latest result and the previous step's final content.
/// Returns (union of inference windows, individual request durations).
/// Parallel requests consume wall time once but retain their own duration
/// for per-turn cache analysis.
fn compute_model_turn_durations(traj: &AtifTrajectory) -> (f64, Vec<f64>) {
    let mut turns: Vec<f64> = Vec::new();
    let mut windows = Vec::new();
    let origin = traj.origin_ts();
    let mut prev_ts = None;
    let mut prev_agent_had_calls = false;
    let mut prev_tool_end = None;
    let mut user_intervened = false;

    for step in &traj.steps {
        if step.is_copied_context == Some(true) {
            continue;
        }
        let activity_end = step.activity_end_ts();
        if step.is_agent() {
            let has_calls = !step.calls().is_empty();
            let step_ts = step.end_ts();
            let inference_end = if has_calls { step_ts } else { activity_end };
            let start = step
                .start_ts()
                .or(if prev_agent_had_calls && !user_intervened {
                    prev_tool_end
                } else {
                    prev_ts
                })
                .or(step_ts);
            if let (Some(s), Some(e)) = (start, inference_end) {
                let dur = (e - s).as_seconds_f64();
                if dur > 0.0 {
                    turns.push(dur);
                    if let Some(origin) = origin {
                        windows
                            .push(((s - origin).as_seconds_f64(), (e - origin).as_seconds_f64()));
                    }
                }
            }
            prev_agent_had_calls = has_calls;
            let completions: Option<Vec<_>> = step
                .calls()
                .iter()
                .map(|call| step.tool_result_ts(call))
                .collect();
            prev_tool_end = completions
                .and_then(|timestamps| timestamps.into_iter().max())
                .map(|end| end.max(activity_end.unwrap_or(end)));
            user_intervened = false;
        } else if step.is_user() {
            user_intervened = true;
            prev_tool_end = None;
        }
        // Clear prev_ts across steps without a timestamp so an unmeasured user
        // or intermediate gap is never attributed to the next model turn.
        prev_ts = activity_end;
    }

    let total = busy_window_secs(windows);
    (total, turns)
}

/// Detect true idle gaps: periods where the agent has finished responding
/// (produced text output) and is waiting for the user's next message.
///
/// A text-bearing tool call is still work in progress. Imported user-source
/// steps may carry only tool feedback or injected context; neither establishes
/// a human idle endpoint.
fn detect_idle_gaps(traj: &AtifTrajectory, threshold: f64) -> Vec<IdleGap> {
    let Some(origin) = traj.origin_ts() else {
        return vec![];
    };
    let mut gaps = Vec::new();
    let steps = &traj.steps;

    for (i, step) in steps.iter().enumerate() {
        if !step.is_agent() || !step.has_text_output() || !step.calls().is_empty() {
            continue;
        }
        let Some(end) = step.activity_end_ts() else {
            continue;
        };

        for (offset, next) in steps[i + 1..].iter().enumerate() {
            if next.is_agent() {
                break; // interaction continued without user input
            }
            if next.is_user() {
                if crate::trace::strip_system_context(next.message.as_deref().unwrap_or(""))
                    .is_empty()
                {
                    continue;
                }
                // Next-turn user step: gap measured to its timestamp when
                // recorded, else to the following agent step's request start.
                let user_ts = next.end_ts().or_else(|| {
                    steps[i + offset + 2..]
                        .iter()
                        .find(|step| step.is_agent())
                        .and_then(|step| step.start_ts())
                });
                if let Some(u) = user_ts {
                    let dur = (u - end).as_seconds_f64();
                    if dur >= threshold {
                        gaps.push(IdleGap {
                            start: (end - origin).as_seconds_f64(),
                            end: (u - origin).as_seconds_f64(),
                            dur,
                        });
                    }
                }
                break;
            }
        }
    }

    // Sort by duration descending — biggest gaps first.
    gaps.sort_by(|a, b| {
        b.dur
            .partial_cmp(&a.dur)
            .unwrap_or(std::cmp::Ordering::Equal)
    });

    gaps
}

// ---------------------------------------------------------------------------
// Perf data extraction for LLM strategy selection
// ---------------------------------------------------------------------------

/// Build the perf data set for LLM strategy selection.
///
/// Pure computation: wall-clock three-way split + top 5 slowest tool calls.
/// The LLM receives raw structured data and freely selects optimization strategies.
pub fn extract_perf_candidates(trajectory: &AtifTrajectory) -> Result<PerfCandidateSet> {
    if trajectory.steps.is_empty() {
        return Ok(PerfCandidateSet::default());
    }

    let stats = compute_stats(trajectory)?;
    if stats.tool_count == 0 && stats.wall_secs <= 0.0 {
        return Ok(PerfCandidateSet::default());
    }

    // Per-turn model inference durations (for prefix_cache strategy).
    let (_, model_turn_secs) = compute_model_turn_durations(trajectory);

    // Per-turn cache token stats (for prefix_cache strategy).
    let cache_turns = extract_cache_turns(trajectory);

    // Top 5 slowest tool calls (for fast_tool strategy).
    let top_tools: Vec<ToolCallRecord> = stats.top_slow.iter().take(5).cloned().collect();

    // Per-tool-name aggregation (for fast_tool strategy).
    let tool_agg = compute_tool_agg(&stats.tool_calls);

    Ok(PerfCandidateSet {
        wall_secs: stats.wall_secs,
        tool_secs: stats.tool_secs,
        model_secs: stats.model_secs,
        idle_secs: stats.idle_secs,
        tool_count: stats.tool_count,
        model_turn_secs,
        cache_turns,
        top_tools,
        tool_agg,
    })
}

/// Aggregate tool calls by name: count, total/avg/max duration.
/// Sorted by total_secs descending (most time-consuming tools first).
fn compute_tool_agg(tool_calls: &[ToolCallRecord]) -> Vec<ToolAggStats> {
    use std::collections::HashMap;
    let mut map: HashMap<&str, (usize, f64, f64)> = HashMap::new(); // (count, total, max)
    for tc in tool_calls {
        let entry = map.entry(tc.name.as_str()).or_insert((0, 0.0, 0.0));
        entry.0 += 1;
        entry.1 += tc.dur;
        if tc.dur > entry.2 {
            entry.2 = tc.dur;
        }
    }
    let mut agg: Vec<ToolAggStats> = map
        .into_iter()
        .map(|(name, (count, total, max))| ToolAggStats {
            name: name.to_string(),
            count,
            total_secs: total,
            avg_secs: if count > 0 { total / count as f64 } else { 0.0 },
            max_secs: max,
        })
        .collect();
    // The aggregation map is a HashMap, whose iteration order is randomized
    // per map instance, so tools tying on total_secs kept the map's random
    // order and the per-tool table reordered between runs of the same trace.
    // Break ties by name.
    agg.sort_by(|a, b| {
        b.total_secs
            .partial_cmp(&a.total_secs)
            .unwrap_or(std::cmp::Ordering::Equal)
            .then_with(|| a.name.cmp(&b.name))
    });
    agg
}

/// Per-step cache token stats from ATIF step metrics.
///
/// `prompt_tokens` semantics differ across providers (Anthropic excludes the
/// cached prefix, OpenAI includes it). When cached > prompt we assume
/// exclusive semantics and add the cached portion back.
fn extract_cache_turns(traj: &AtifTrajectory) -> Vec<CacheTurn> {
    let mut turns = Vec::new();
    for step in traj.steps.iter().filter(|s| s.is_agent()) {
        let Some(m) = step.metrics.as_ref() else {
            continue;
        };
        let Some(prompt) = m.prompt_tokens else {
            continue;
        };
        let cached = m.cached_tokens.unwrap_or(0) as u64;
        let prompt = prompt as u64;
        let prompt_total = if cached > prompt {
            prompt + cached
        } else {
            prompt
        };
        turns.push(CacheTurn {
            prompt_tokens: prompt_total,
            cached_tokens: cached,
        });
    }
    turns
}

/// Sum of user idle gaps in the fragmented range. Kept for tool window use
/// by sibling modules via `crate::trace::tool_window_secs`.
#[allow(dead_code)]
pub(crate) fn step_tool_window(traj: &AtifTrajectory, idx: usize) -> f64 {
    tool_window_secs(traj, idx)
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;

    fn traj(steps_json: &str) -> AtifTrajectory {
        AtifTrajectory::from_json(&format!(
            r#"{{"schema_version":"ATIF-v1.6","session_id":"s1",
                "agent":{{"name":"a","version":"1","model_name":"m1"}},"steps":{steps_json}}}"#
        ))
        .unwrap()
    }

    #[test]
    fn tool_agg_breaks_total_secs_ties_by_name() {
        // The aggregation map is a HashMap, whose iteration order is
        // randomized per map instance, so a duration-only sort could list
        // equally slow tools in either order.
        fn call(name: &str, dur: f64, i: usize) -> crate::types::ToolCallRecord {
            crate::types::ToolCallRecord {
                name: name.into(),
                call_id: format!("{name}-{i}"),
                start: 0.0,
                dur,
                cmd: String::new(),
                err: false,
                target: None,
                extra_targets: Vec::new(),
                command: None,
                result_tokens: None,
            }
        }
        let calls = vec![
            call("zeta", 1.0, 1),
            call("alpha", 1.0, 2),
            call("mid", 2.0, 3),
        ];

        for _ in 0..16 {
            let agg = compute_tool_agg(&calls);
            let names: Vec<&str> = agg.iter().map(|a| a.name.as_str()).collect();
            assert_eq!(
                names,
                vec!["mid", "alpha", "zeta"],
                "a total_secs tie must not follow the map's iteration order"
            );
        }
    }

    #[test]
    fn test_empty_trajectory() {
        let stats = compute_stats(&traj("[]")).unwrap();
        assert_eq!(stats.tool_count, 0);
        assert_eq!(stats.wall_secs, 0.0);
    }

    #[test]
    fn test_tool_window_basic() {
        // Step1 issues a Bash call, ends at t=1; step2's request starts at t=3.5
        // → tool window 2.5s.
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "extra":{"start_timestamp":"2026-07-02T06:30:00.000Z"},
             "tool_calls":[{"tool_call_id":"call_001","function_name":"Bash","arguments":{"command":"echo hello"}}],
             "observation":{"results":[{"source_call_id":"call_001","content":"hello"}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:05.000Z",
             "extra":{"start_timestamp":"2026-07-02T06:30:03.500Z"},
             "message":"done"}
        ]"#,
        ))
        .unwrap();

        assert_eq!(stats.tool_count, 1);
        assert_eq!(stats.tool_calls[0].name, "Bash");
        assert_eq!(stats.tool_calls[0].call_id, "call_001");
        assert!((stats.tool_calls[0].dur - 2.5).abs() < 0.01);
        assert!(!stats.tool_calls[0].err);
    }

    #[test]
    fn test_idle_gap_detection() {
        // Agent responds with text at t=1s, user replies at t=120s → 119s idle.
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"do something"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"done"},
            {"step_id":3,"source":"user","timestamp":"2026-07-02T06:32:00.000Z","message":"next task"},
            {"step_id":4,"source":"agent","timestamp":"2026-07-02T06:32:01.000Z","message":"ok"}
        ]"#,
        ))
        .unwrap();

        assert_eq!(stats.idle_gaps.len(), 1);
        assert!(stats.idle_gaps[0].dur > 100.0);
    }

    #[test]
    fn injected_context_user_step_before_human_reply_does_not_drop_idle_gap() {
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"do something"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"done"},
            {"step_id":3,"source":"user","timestamp":"2026-07-02T06:30:02.000Z","message":"<system-reminder>hook context</system-reminder>"},
            {"step_id":4,"source":"user","timestamp":"2026-07-02T06:32:01.000Z","message":"next task"},
            {"step_id":5,"source":"agent","timestamp":"2026-07-02T06:32:02.000Z","message":"ok"}
        ]"#,
        ))
        .unwrap();

        assert_eq!(stats.idle_gaps.len(), 1);
        assert!((stats.idle_gaps[0].dur - 120.0).abs() < 0.01);

        let frag_stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"do something"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"done"},
            {"step_id":3,"source":"user","timestamp":"2026-07-02T06:30:02.000Z","message":"<system-reminder>hook context</system-reminder>"},
            {"step_id":4,"source":"user","timestamp":"2026-07-02T06:30:21.000Z","message":"next task"},
            {"step_id":5,"source":"agent","timestamp":"2026-07-02T06:30:22.000Z","message":"ok"}
        ]"#,
        ))
        .unwrap();
        assert!(frag_stats.idle_gaps.is_empty());
        assert!((frag_stats.frag_idle_secs - 20.0).abs() < 0.01);

        // If only injected context appears before the agent continues, still no idle gap.
        let no_human = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"do something"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"done"},
            {"step_id":3,"source":"user","timestamp":"2026-07-02T06:32:00.000Z","message":"<system-reminder>hook context</system-reminder>"},
            {"step_id":4,"source":"agent","timestamp":"2026-07-02T06:32:01.000Z","message":"ok"}
        ]"#,
        ))
        .unwrap();
        assert!(no_human.idle_gaps.is_empty());
    }

    #[test]
    fn test_model_inference_not_counted_as_idle() {
        // Two consecutive tool steps: step2 spans t=61→t=120 (59s model time),
        // tool window between step1 end (t=1) and step2 start (t=61) is 60s tool.
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "extra":{"start_timestamp":"2026-07-02T06:30:00.000Z"},
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"ls"}}],
             "observation":{"results":[{"source_call_id":"c1","content":""}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:32:00.000Z",
             "extra":{"start_timestamp":"2026-07-02T06:31:01.000Z"},
             "tool_calls":[{"tool_call_id":"c2","function_name":"Bash","arguments":{"command":"pwd"}}]}
        ]"#,
        ))
        .unwrap();

        assert_eq!(stats.tool_count, 2);
        assert_eq!(stats.idle_gaps.len(), 0);
        // model = 1s (step1) + 59s (step2) = 60s
        assert!((stats.model_secs - 60.0).abs() < 0.01);
        // tool window = 60s (step1); step2's calls have no next step → 0
        assert!((stats.tool_secs - 60.0).abs() < 0.01);
    }

    #[test]
    fn test_wall_clock_split_orthogonal() {
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "extra":{"start_timestamp":"2026-07-02T06:30:00.000Z"},
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"ls"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"ok"}]}},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:10.000Z",
             "extra":{"start_timestamp":"2026-07-02T06:30:07.000Z"},
             "message":"done"}
        ]"#,
        ))
        .unwrap();

        // wall = 10s; model = 2 + 3 = 5s; tool = 7 − 2 = 5s; idle = 0
        assert!((stats.wall_secs - 10.0).abs() < 0.01);
        assert!((stats.tool_secs - 5.0).abs() < 0.01);
        assert!((stats.model_secs - 5.0).abs() < 0.01);
        assert!(stats.idle_secs < 0.01);
    }

    #[test]
    fn test_error_call_marked() {
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:00.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"WebFetch","arguments":{"url":"https://example.com"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"Error: request timed out"}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:30.000Z","message":"failed"}
        ]"#,
        ))
        .unwrap();

        assert_eq!(stats.tool_count, 1);
        assert!(stats.tool_calls[0].err);
        assert_eq!(stats.tool_calls[0].name, "WebFetch");
        // No start_timestamp on step2 → window measured to its end: 30s.
        assert!((stats.tool_calls[0].dur - 30.0).abs() < 0.01);
    }

    #[test]
    fn test_parallel_calls_share_window() {
        // Two parallel calls in one step share the 10s window → 5s each,
        // tool_secs stays 10s.
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:00.000Z",
             "tool_calls":[
                {"tool_call_id":"c1","function_name":"Read","arguments":{"file_path":"/a"}},
                {"tool_call_id":"c2","function_name":"Read","arguments":{"file_path":"/b"}}],
             "observation":{"results":[
                {"source_call_id":"c1","content":"a"},
                {"source_call_id":"c2","content":"b"}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:10.000Z","message":"done"}
        ]"#,
        ))
        .unwrap();

        assert_eq!(stats.tool_count, 2);
        assert!((stats.tool_calls[0].dur - 5.0).abs() < 0.01);
        assert!((stats.tool_secs - 10.0).abs() < 0.01);
    }

    #[test]
    fn test_extract_perf_candidates_top_tools() {
        let set = extract_perf_candidates(&traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:00.000Z",
             "metrics":{"prompt_tokens":100,"cached_tokens":80},
             "tool_calls":[{"tool_call_id":"c1","function_name":"WebFetch","arguments":{"url":"https://a.com"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"ok"}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:20.000Z",
             "tool_calls":[{"tool_call_id":"c2","function_name":"WebFetch","arguments":{"url":"https://b.com"}}],
             "observation":{"results":[{"source_call_id":"c2","content":"Error: timeout"}]}},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:50.000Z","message":"done"}
        ]"#,
        ))
        .expect("extract");

        assert_eq!(set.top_tools.len(), 2);
        assert_eq!(set.top_tools[0].name, "WebFetch");
        assert!((set.top_tools[0].dur - 30.0).abs() < 0.1); // errored one is slower
        assert!(set.top_tools[0].err);
        assert!((set.top_tools[1].dur - 20.0).abs() < 0.1);
        assert!(!set.top_tools[1].err);
        // cache turn picked up from step metrics
        assert_eq!(set.cache_turns.len(), 1);
        assert_eq!(set.cache_turns[0].cached_tokens, 80);
    }

    #[test]
    fn test_extract_perf_candidates_empty() {
        let set = extract_perf_candidates(&traj("[]")).expect("extract");
        assert!(set.top_tools.is_empty());
    }

    /// The wall-clock split must stay within the wall: when
    /// `extra.start_timestamp` is unrecorded, the model-time fallback
    /// (previous step's end -> this step's end) claims the very interval
    /// `tool_window_secs` already books as the preceding tool step's
    /// execution window (it falls back to this step's end under the same
    /// condition), so tool + model exceeds wall_secs.
    #[test]
    fn wall_clock_split_does_not_double_book_missing_start_gaps() {
        // No start_timestamp anywhere: the 30s gap between the two steps is
        // the Bash call's execution window.
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:00.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"sleep 30"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"ok"}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:30.000Z","message":"done"}
        ]"#,
        ))
        .unwrap();

        assert!(
            (stats.tool_secs - 30.0).abs() < 0.01,
            "the inter-step gap is the tool window"
        );
        assert!(
            stats.tool_secs + stats.model_secs <= stats.wall_secs + 0.01,
            "tool {:.1}s + model {:.1}s must stay within wall {:.1}s",
            stats.tool_secs,
            stats.model_secs,
            stats.wall_secs
        );
    }

    /// The fallback must keep measuring model time across gaps that no tool
    /// window claims (the previous agent step produced text only): dropping
    /// the fallback entirely would hide genuine thinking time.
    #[test]
    fn missing_start_gap_after_a_text_step_still_counts_as_model_time() {
        let stats = compute_stats(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:05.000Z","message":"hmm"},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:30.000Z","message":"done"}
        ]"#,
        ))
        .unwrap();

        assert!(
            (stats.model_secs - 30.0).abs() < 0.01,
            "5s + 25s of post-trigger thinking is the fallback's model time, got {:.1}",
            stats.model_secs
        );
    }
}
