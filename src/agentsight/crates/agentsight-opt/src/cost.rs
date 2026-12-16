//! Cost analyzer — pure computation + LLM waste identification.
//!
//! Pure computation: walks ATIF steps and computes content size breakdown,
//! redundant call detection, per-step token replay model, and cost findings.
//! Also extracts structured waste candidates for the LLM to judge.
//!
//! LLM layer (`llm` module): sends candidates to the LLM for waste judgment,
//! then joins verdicts back to produce the final WasteReport.

pub mod llm;
mod prompts;

use std::collections::HashMap;

use anyhow::Result;
use chrono::{DateTime, Utc};

use crate::atif::{observation_result_is_error, truncate_chars, AtifStep, AtifTrajectory};
use crate::types::{
    CostFinding, CostHeadroom, CostRatioMetrics, CostSegment, CostStats, LlmCall,
    RedundantCallGroup, TurnLedgerRow, WasteCandidate, WasteCandidateSet,
};

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/// Minimum call count to flag a group as redundant.
const REDUNDANT_MIN_COUNT: usize = 3;

/// Maximum command signature characters displayed in a report.
const CMD_SIG_CHARS: usize = 80;

/// char→token ratio version tag, for auditability.
const TOKEN_RATIO_VERSION: &str = "v1-cjk1.5-latin4";

/// Prefix-caching threshold: static region must exceed this to be worth caching.
const PREFIX_CACHE_MIN: usize = 2000;
/// History-prune threshold: accumulated assistant history in tokens.
const HISTORY_PRUNE_MIN: usize = 2000;
/// History-prune threshold: minimum step index (0-based) before pruning applies.
const HISTORY_PRUNE_MIN_STEP: usize = 5;
/// Fraction of accumulated assistant history considered prunable/summarizable.
const HISTORY_PRUNE_FRAC: f64 = 0.6;
/// Tool-trim threshold: a single tool output above this (tokens) is oversized.
const TOOL_TRIM_MIN: usize = 2000;
/// Fraction of an oversized tool output considered truncatable.
const TOOL_TRIM_FRAC: f64 = 0.7;
/// A single user message above this (tokens) is a Prompt-Compression candidate.
const USER_LARGE_MIN: usize = 1500;
/// How many top offenders to surface as evidence per candidate.
const EVIDENCE_TOP_N: usize = 3;
/// Max characters for an evidence snippet (UTF-8 safe).
const SNIPPET_CHARS: usize = 180;
/// Fraction of an oversized user prompt considered compressible.
const PROMPT_COMPRESS_FRAC: f64 = 0.6;

// ── Playbook v1.1 admission gates (ratio-based, see
// docs/design/cost/optimization-playbook.md). Candidate admission uses only
// relative shares — absolute token thresholds above are kept solely for the
// per-step flame-chart fields (cacheable/trimmable/…). ──

/// 统一噪声线: cited in prompts as a reference line and enforced only in
/// cache-discount arbitration (agent-first: no Rust-side candidate filtering).
pub(crate) const NOISE_LINE: f64 = 0.03;

/// Materiality gate for detour findings: segments shorter than this are not
/// worth a report row (deterministic arbitration, mirrors the prompt's own
/// threshold so the model does not pad the report with 1-2 turn micro-pits).
pub(crate) const MIN_DETOUR_TURNS: usize = 5;
/// Cached tokens bill at roughly this fraction of the full input price.
pub(crate) const CACHED_PRICE_RATIO: f64 = 0.25;
/// When at least this fraction of agent steps are empty shells (no message,
/// no reasoning, no tool calls/results, no usage), the assistant side of the
/// trajectory was lost upstream and cost verdicts would rest on user/system
/// bytes alone — treat the input as degraded and stay conservative.
const DEGRADED_EMPTY_AGENT_RATIO: f64 = 0.8;

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

/// Compute cost statistics from an ATIF trajectory (pure computation, no LLM).
pub fn compute_cost(trajectory: &AtifTrajectory) -> Result<CostStats> {
    if trajectory.steps.is_empty() {
        let (total_real_input_tok, total_real_output_tok, total_real_cached_tok) =
            session_usage_totals(trajectory, &[]);
        return Ok(CostStats {
            total_events: 0,
            total_chars: 0,
            breakdown: vec![],
            redundant_calls: vec![],
            findings: vec![],
            calls: vec![],
            model: String::new(),
            token_ratio_version: String::new(),
            usage_steps: 0,
            total_real_input_tok,
            total_real_output_tok,
            total_real_cached_tok,
            headroom: CostHeadroom::default(),
        });
    }

    let total_events = trajectory.steps.len();

    // Accumulators for content categories.
    let mut tool_result_chars: usize = 0;
    // Replayed user context is content, but is not a captured call's result.
    let mut agent_result_chars: usize = 0;
    let mut tool_input_chars: usize = 0;
    let mut thinking_chars: usize = 0;
    let mut text_chars: usize = 0;
    let mut user_input_chars: usize = 0;
    let mut system_chars: usize = 0;
    let mut total_chars: usize = 0;

    // Track tool calls for redundancy detection.
    // Key: (tool_name, cmd_signature)
    let mut tool_sig_counts: HashMap<(String, String), usize> = HashMap::new();

    for step in &trajectory.steps {
        match step.source.as_str() {
            "agent" => {
                if let Some(r) = step.reasoning_content.as_deref() {
                    let chars = r.chars().count();
                    thinking_chars += chars;
                    total_chars += chars;
                }
                if let Some(m) = step.message.as_deref() {
                    let chars = m.chars().count();
                    text_chars += chars;
                    total_chars += chars;
                }
                for call in step.calls() {
                    let chars = call.arguments.to_string().chars().count();
                    tool_input_chars += chars;
                    total_chars += chars;
                    // Summaries are for display: different long paths or
                    // arguments can share the same truncated prefix.
                    let sig = call.command_summary(usize::MAX);
                    if step.is_agent() {
                        *tool_sig_counts
                            .entry((call.function_name.clone(), sig))
                            .or_insert(0) += 1;
                    }
                }
            }
            "user" => {
                let chars = step.message.as_deref().unwrap_or("").chars().count();
                user_input_chars += chars;
                total_chars += chars;
            }
            "system" => {
                let chars = step.message.as_deref().unwrap_or("").chars().count();
                system_chars += chars;
                total_chars += chars;
            }
            _ => {}
        }
        for result in step.results() {
            let chars = result.content.as_deref().unwrap_or("").chars().count();
            tool_result_chars += chars;
            if step.is_agent() {
                agent_result_chars += chars;
            }
            total_chars += chars;
        }
    }

    // Build breakdown sorted by chars descending.
    let mut segments = vec![
        ("工具返回", tool_result_chars),
        ("工具入参", tool_input_chars),
        ("思考", thinking_chars),
        ("回复正文", text_chars),
        ("用户输入", user_input_chars),
        ("系统/元信息", system_chars),
    ];
    segments.sort_by_key(|seg| std::cmp::Reverse(seg.1));

    let breakdown: Vec<CostSegment> = segments
        .into_iter()
        .map(|(label, chars)| CostSegment {
            label: label.to_string(),
            chars,
            pct: if total_chars > 0 {
                (chars as f64 / total_chars as f64) * 100.0
            } else {
                0.0
            },
        })
        .collect();

    // Redundancy detection: find tool signatures called >= REDUNDANT_MIN_COUNT times.
    let mut redundant_calls: Vec<(String, String, RedundantCallGroup)> = tool_sig_counts
        .iter()
        .filter(|(_, &count)| count >= REDUNDANT_MIN_COUNT)
        .map(|((name, sig), &count)| {
            let avg_result_chars = if agent_result_chars > 0 && !tool_sig_counts.is_empty() {
                agent_result_chars / tool_sig_counts.values().sum::<usize>().max(1)
            } else {
                0
            };
            let wasted = (count - 1) * avg_result_chars;
            (
                name.clone(),
                sig.clone(),
                RedundantCallGroup {
                    name: name.clone(),
                    cmd_sig: truncate_chars(sig, CMD_SIG_CHARS),
                    count,
                    wasted_chars: wasted,
                },
            )
        })
        .collect();
    // `tool_sig_counts` is a HashMap, whose iteration order is randomized per
    // map instance, so groups tying on count kept the map's random order and
    // the waste table reordered between runs of the same trajectory. Break
    // ties by signature, the way 947a9bde2 broke aggregate ties by name.
    redundant_calls.sort_by(|a, b| {
        a.2.count
            .cmp(&b.2.count)
            .reverse()
            .then_with(|| a.0.cmp(&b.0))
            .then_with(|| a.1.cmp(&b.1))
    });
    let redundant_calls = redundant_calls
        .into_iter()
        .map(|(_, _, group)| group)
        .collect();

    // Generate findings. Reserved for data-quality warnings only (degraded
    // capture, below) — heuristic insights (tool dominance, redundant calls,
    // thinking ratio) were dropped: they duplicated the flame chart / waste
    // table and read like alarms above them.
    let mut findings = Vec::new();

    // Per-step replay model: the token flame chart data.
    let mut calls = compute_llm_calls(trajectory);
    let model = trajectory.model_name();

    // Degraded capture: the replay model is built from user/system bytes only,
    // so a headroom percentage would be confidently wrong (observed: 98%
    // "optimizable" on trajectories whose assistant side was lost upstream).
    // Totals stay (the replayed volume did happen); every "savable" quantity is
    // zeroed so no card, step panel, or suggestion contradicts the warning.
    let (agent_steps, empty_agent_steps) = empty_agent_stats(trajectory);
    let degraded = agent_steps > 0
        && empty_agent_steps as f64 / agent_steps as f64 >= DEGRADED_EMPTY_AGENT_RATIO;
    let headroom = if degraded {
        findings.insert(
            0,
            CostFinding {
                severity: "high".to_string(),
                html: format!(
                    "<b>{empty_agent_steps}/{agent_steps}</b> 个 agent 步无消息、无工具调用且无 usage（疑似采集不完整）。\
                     体积与 token 数字仅反映用户/系统侧内容，<b>不可作为优化依据</b>。"
                ),
            },
        );
        for c in calls.iter_mut() {
            c.cacheable = 0;
            c.history_prunable = 0;
            c.trimmable = 0;
            c.prunable = 0;
            c.removable_turn = false;
        }
        CostHeadroom {
            total_input_tok: calls.iter().map(ctx_total).sum(),
            total_output_tok: calls.iter().map(|c| c.output_tokens).sum(),
            ..CostHeadroom::default()
        }
    } else {
        compute_headroom(&calls)
    };

    let (total_real_input_tok, total_real_output_tok, total_real_cached_tok) =
        session_usage_totals(trajectory, &calls);
    Ok(CostStats {
        total_events,
        total_chars,
        breakdown,
        redundant_calls,
        findings,
        usage_steps: calls
            .iter()
            .filter(|c| c.real_prompt_tokens.is_some())
            .count(),
        total_real_input_tok,
        total_real_output_tok,
        total_real_cached_tok,
        calls,
        model,
        token_ratio_version: TOKEN_RATIO_VERSION.to_string(),
        headroom,
    })
}

// ---------------------------------------------------------------------------
// Per-step token replay model (drives the token flame chart)
// ---------------------------------------------------------------------------

/// Language-aware char→token estimation (no tokenizer).
/// CJK ≈ 1.5 chars/token; Latin/code ≈ 4 chars/token.
fn estimate_tokens(s: &str) -> usize {
    let mut cjk = 0usize;
    let mut other = 0usize;
    for c in s.chars() {
        if is_cjk(c) {
            cjk += 1;
        } else {
            other += 1;
        }
    }
    (cjk as f64 / 1.5 + other as f64 / 4.0).round() as usize
}

/// Whether a char belongs to a CJK / fullwidth block (denser token packing).
fn is_cjk(c: char) -> bool {
    let u = c as u32;
    (0x4E00..=0x9FFF).contains(&u)      // CJK Unified Ideographs
        || (0x3400..=0x4DBF).contains(&u) // CJK Ext A
        || (0x3040..=0x30FF).contains(&u) // Hiragana + Katakana
        || (0xAC00..=0xD7AF).contains(&u) // Hangul syllables
        || (0xF900..=0xFAFF).contains(&u) // CJK compatibility
        || (0xFF00..=0xFFEF).contains(&u) // Fullwidth forms
}

/// Real token counts from ATIF step metrics (normalized across API styles).
///
/// `prompt_tokens` semantics differ per provider: Anthropic excludes the
/// cached prefix while OpenAI includes it. When cached > prompt we assume
/// exclusive semantics and add the cached portion back to get the full
/// billed prompt size.
#[derive(Debug, Clone, Copy, Default)]
pub(crate) struct UsageBlock {
    prompt_total: Option<u64>,
    completion: Option<u64>,
    cached: Option<u64>,
}

fn normalize_prompt_total(prompt: u64, cached: Option<u64>) -> u64 {
    match cached {
        Some(c) if c > prompt => prompt.saturating_add(c),
        _ => prompt,
    }
}

/// Resolve session-level `(input, output, cached)` totals, preferring ATIF
/// `final_metrics` and normalizing Anthropic-style exclusive `cached > prompt`.
///
/// When `final_metrics.total_prompt_tokens` is present without
/// `total_cached_tokens`, fall back to `total_cached` (the summed per-step
/// cached count) solely as the `cached > prompt` normalization hint so
/// session totals preserve `input >= cached` instead of reporting `m3 > 1`.
fn session_usage_totals(trajectory: &AtifTrajectory, calls: &[LlmCall]) -> (u64, u64, u64) {
    let final_metrics = trajectory.final_metrics.as_ref();
    let total_cached = final_metrics
        .and_then(|metrics| metrics.total_cached_tokens)
        .unwrap_or_else(|| calls.iter().filter_map(|c| c.real_cached_tokens).sum());
    let cached_hint = final_metrics
        .and_then(|metrics| metrics.total_cached_tokens)
        .or(Some(total_cached).filter(|&c| c > 0));
    let total_input = final_metrics
        .and_then(|metrics| metrics.total_prompt_tokens)
        .map(|prompt| normalize_prompt_total(prompt, cached_hint))
        .unwrap_or_else(|| calls.iter().filter_map(|c| c.real_prompt_tokens).sum());
    let total_output = final_metrics
        .and_then(|metrics| metrics.total_completion_tokens)
        .unwrap_or_else(|| calls.iter().filter_map(|c| c.real_completion_tokens).sum());
    (total_input, total_output, total_cached)
}

fn parse_usage(step: &AtifStep) -> Option<UsageBlock> {
    if step.is_copied_context == Some(true) {
        return None;
    }
    let m = step.metrics.as_ref()?;
    let prompt = m.prompt_tokens.map(u64::from);
    let completion = m.completion_tokens.map(u64::from);
    let cached = m.cached_tokens.map(u64::from);
    if prompt.is_none() && completion.is_none() {
        return None;
    }
    let prompt_total = prompt.map(|p| normalize_prompt_total(p, cached));
    Some(UsageBlock {
        prompt_total,
        completion,
        cached,
    })
}

/// Count (agent steps, empty-shell agent steps). An empty shell carries no
/// message, no reasoning, no tool calls/results, and no usage — the typical
/// residue of an upstream capture failure that lost the assistant side.
fn empty_agent_stats(traj: &AtifTrajectory) -> (usize, usize) {
    let mut total = 0usize;
    let mut empty = 0usize;
    for step in &traj.steps {
        if !step.is_agent() {
            continue;
        }
        total += 1;
        let has_content = step
            .reasoning_content
            .as_deref()
            .is_some_and(|s| !s.is_empty())
            || step.message.as_deref().is_some_and(|s| !s.is_empty())
            || !step.calls().is_empty()
            || !step.results().is_empty();
        if !has_content && parse_usage(step).is_none() {
            empty += 1;
        }
    }
    (total, empty)
}

/// Whether the assistant side of this trajectory is too incomplete to audit.
pub(crate) fn is_content_degraded(traj: &AtifTrajectory) -> bool {
    let (total, empty) = empty_agent_stats(traj);
    total > 0 && empty as f64 / total as f64 >= DEGRADED_EMPTY_AGENT_RATIO
}

/// Per-turn metadata kept aside to compute `removable_turn` in a second pass.
struct TurnMeta {
    actions: Vec<(String, serde_json::Value)>,
    user_turn: usize,
    all_calls_errored: bool,
    has_tool: bool,
}

/// Accumulating builder for the replay model.
struct CallBuilder {
    calls: Vec<LlmCall>,
    metas: Vec<TurnMeta>,
    origin: DateTime<Utc>,
    system_prompt: usize,
    tool_definitions: usize,
    // history accumulated *before* the current step (the replayed context)
    hist_user: usize,
    hist_assistant: usize,
    hist_tool: usize,
    hist_trimmable: usize, // cumulative truncatable tokens from oversized tool outputs
}

impl CallBuilder {
    fn new(origin: DateTime<Utc>, tool_definitions: usize) -> Self {
        Self {
            calls: Vec::new(),
            metas: Vec::new(),
            origin,
            system_prompt: 0,
            tool_definitions,
            hist_user: 0,
            hist_assistant: 0,
            hist_tool: 0,
            hist_trimmable: 0,
        }
    }

    /// Finalize one agent step into an `LlmCall`, then fold its output into history.
    fn finalize(
        &mut self,
        turn_ts: DateTime<Utc>,
        turn_output: usize,
        label: Option<String>,
        meta: TurnMeta,
        usage: Option<UsageBlock>,
    ) {
        let step_id = self.calls.len();

        // Static region: system prompt + skill/tool definitions (injected by caller).
        let system_prompt = self.system_prompt;
        let skill_definitions = 0;
        let tool_definitions = self.tool_definitions;
        let static_region = system_prompt + skill_definitions + tool_definitions;
        let injected_context = 0;

        // Payload-layer optimizable amounts (threshold rules).
        let cacheable = if static_region > PREFIX_CACHE_MIN {
            static_region
        } else {
            0
        };
        let history_prunable =
            if self.hist_assistant > HISTORY_PRUNE_MIN && step_id >= HISTORY_PRUNE_MIN_STEP {
                (self.hist_assistant as f64 * HISTORY_PRUNE_FRAC).round() as usize
            } else {
                0
            };
        let trimmable = self.hist_trimmable;
        let prunable = if injected_context > 0 {
            (injected_context as f64 * 0.5).round() as usize
        } else {
            0
        };

        let secs = (turn_ts - self.origin).num_seconds().max(0);
        let time = format!("{:02}:{:02}", secs / 60, secs % 60);

        // Real completion is billing truth when available; estimate is the fallback.
        let real_completion = usage.and_then(|u| u.completion);
        let output_tokens = real_completion.map(|v| v as usize).unwrap_or(turn_output);

        self.calls.push(LlmCall {
            step_id,
            time,
            label: label.unwrap_or_else(|| "text-only".to_string()),
            system_prompt,
            skill_definitions,
            tool_definitions,
            user_messages: self.hist_user,
            assistant_messages: self.hist_assistant,
            tool_results: self.hist_tool,
            injected_context,
            output_tokens,
            cacheable,
            history_prunable,
            trimmable,
            prunable,
            removable_turn: false,
            real_prompt_tokens: usage.and_then(|u| u.prompt_total),
            real_completion_tokens: real_completion,
            real_cached_tokens: usage.and_then(|u| u.cached),
        });
        self.metas.push(meta);

        // This turn's output becomes replayed assistant history for later steps.
        self.hist_assistant += output_tokens;
    }
}

fn estimate_tool_definitions(traj: &AtifTrajectory) -> usize {
    let defs = traj
        .agent
        .as_ref()
        .and_then(|a| a.tool_definitions.as_deref());
    match defs {
        None | Some([]) => 0,
        Some(defs) => serde_json::to_string(defs).map_or(0, |json| estimate_tokens(&json)),
    }
}

/// Walk ATIF steps and compute the replay breakdown. Each non-copied agent
/// step is one LLM call; its observation becomes replayed tool history for
/// the following steps.
fn compute_llm_calls(traj: &AtifTrajectory) -> Vec<LlmCall> {
    let origin = traj.origin_ts().unwrap_or_default();
    let mut b = CallBuilder::new(origin, estimate_tool_definitions(traj));
    let mut user_turn = 0usize;
    let mut system_chars = 0usize;

    for step in &traj.steps {
        if step
            .extra
            .as_ref()
            .and_then(|extra| extra.get(agentsight_atif::EXTRA_REQUEST_CONTEXT_SNAPSHOT))
            .and_then(serde_json::Value::as_bool)
            == Some(true)
        {
            b.hist_user = 0;
            b.hist_assistant = 0;
            b.hist_tool = 0;
            b.hist_trimmable = 0;
        }
        match step.source.as_str() {
            "system" => {
                // Only producer-declared snapshots replace earlier messages.
                // Plain ATIF system messages can add instructions mid-session.
                if step
                    .extra
                    .as_ref()
                    .and_then(|extra| extra.get(agentsight_atif::EXTRA_SYSTEM_PROMPT_SNAPSHOT))
                    .and_then(serde_json::Value::as_bool)
                    == Some(true)
                {
                    system_chars = 0;
                }
                system_chars += step.message.as_deref().unwrap_or("").chars().count();
                b.system_prompt = estimate_tokens_from_chars(system_chars);
            }
            "agent" => {
                let mut turn_output = 0usize;
                if let Some(r) = step.reasoning_content.as_deref() {
                    turn_output += estimate_tokens(r);
                }
                if let Some(m) = step.message.as_deref() {
                    turn_output += estimate_tokens(m);
                }
                let mut label: Option<String> = None;
                let mut actions = Vec::new();
                for call in step.calls() {
                    // Tool-call args are model-generated output, replayed as history.
                    turn_output += estimate_tokens(&call.arguments.to_string());
                    if label.is_none() {
                        label = Some(call.function_name.clone());
                    }
                    actions.push((call.function_name.clone(), call.arguments.clone()));
                }
                let has_tool = !step.calls().is_empty();
                let all_calls_errored = has_tool
                    && !step.results().is_empty()
                    && step.results().iter().all(observation_result_is_error)
                    && step.calls().iter().enumerate().all(|(index, call)| {
                        step.results().iter().any(|result| {
                            result.source_call_id.as_deref().is_some_and(|id| {
                                agentsight_atif::resolve_call_id(
                                    id,
                                    step.calls().iter().map(|call| call.tool_call_id.as_str()),
                                ) == Some(call.tool_call_id.as_str())
                            })
                        }) || (step
                            .results()
                            .iter()
                            .all(|result| result.source_call_id.is_none())
                            && index < step.results().len())
                    });

                let turn_ts = step.end_ts().unwrap_or(origin);
                if step.is_copied_context == Some(true) {
                    b.hist_assistant += turn_output;
                } else {
                    b.finalize(
                        turn_ts,
                        turn_output,
                        label,
                        TurnMeta {
                            actions,
                            user_turn,
                            all_calls_errored,
                            has_tool,
                        },
                        parse_usage(step),
                    );
                }
            }
            "user" => {
                if step.is_user() {
                    user_turn += 1;
                }
                b.hist_user += estimate_tokens(step.message.as_deref().unwrap_or(""));
            }
            _ => {}
        }
        // Replayed context can carry observations on a user step when the
        // issuing call predates the captured conversation.
        for result in step.results() {
            let toks = estimate_tokens(result.content.as_deref().unwrap_or(""));
            b.hist_tool += toks;
            if toks > TOOL_TRIM_MIN {
                b.hist_trimmable += (toks as f64 * TOOL_TRIM_FRAC).round() as usize;
            }
        }
    }

    // Second pass: orchestration-layer heuristic for removable_turn.
    // Repeating one action does not make the whole parallel batch redundant.
    // A new user turn can explicitly request a repeat, so compare complete
    // action batches only within the same user turn. Failed-call handling is
    // independent of this duplicate-action heuristic.
    for i in 0..b.calls.len() {
        let m = &b.metas[i];
        let dup = i > 0
            && !m.actions.is_empty()
            && b.metas[i - 1].user_turn == m.user_turn
            && b.metas[i - 1].actions == m.actions;
        b.calls[i].removable_turn = dup || (m.has_tool && m.all_calls_errored);
    }

    calibrate_calls(&mut b.calls);

    b.calls
}

/// Calibrate estimated context categories against real usage (真值定总量、估算定比例).
///
/// 1. The minimum surplus of (real prompt − estimated context) across usage-carrying
///    steps is constant per step → added to `system_prompt` as unmeasured static
///    overhead (unrecorded system prompt, skill definitions, or injected context).
/// 2. Each usage-carrying step's categories are then scaled so their sum equals
///    `real_prompt_tokens`; threshold-derived amounts are re-derived on calibrated
///    values. Steps without usage keep pure estimates.
fn calibrate_calls(calls: &mut [LlmCall]) {
    let est_sum = |c: &LlmCall| {
        c.system_prompt
            + c.skill_definitions
            + c.tool_definitions
            + c.user_messages
            + c.assistant_messages
            + c.tool_results
            + c.injected_context
    };

    let static_floor = calls
        .iter()
        .filter_map(|c| {
            c.real_prompt_tokens
                .map(|rp| (rp as i64 - est_sum(c) as i64).max(0))
        })
        .min()
        .unwrap_or(0) as usize;

    for c in calls.iter_mut() {
        let Some(rp) = c.real_prompt_tokens else {
            continue;
        };
        let rp = rp as usize;

        c.system_prompt += static_floor;
        let est = est_sum(c);
        if est > 0 {
            let scale = rp as f64 / est as f64;
            for f in [
                &mut c.system_prompt,
                &mut c.skill_definitions,
                &mut c.tool_definitions,
                &mut c.user_messages,
                &mut c.assistant_messages,
                &mut c.tool_results,
                &mut c.injected_context,
            ] {
                *f = (*f as f64 * scale).round() as usize;
            }
            c.trimmable = (c.trimmable as f64 * scale).round() as usize;
            // Absorb rounding drift into the largest context category.
            let drift = rp as i64 - est_sum(c) as i64;
            let largest = [
                &mut c.assistant_messages,
                &mut c.tool_results,
                &mut c.user_messages,
                &mut c.tool_definitions,
                &mut c.system_prompt,
            ]
            .into_iter()
            .max_by_key(|f| **f);
            if let Some(f) = largest {
                *f = (*f as i64 + drift).max(0) as usize;
            }
        } else {
            // Nothing measurable at all → whole context is the static region.
            c.system_prompt = rp;
        }

        // Re-derive threshold rules on calibrated values.
        let static_region = c.system_prompt + c.skill_definitions + c.tool_definitions;
        c.cacheable = if static_region > PREFIX_CACHE_MIN {
            static_region
        } else {
            0
        };
        c.history_prunable =
            if c.assistant_messages > HISTORY_PRUNE_MIN && c.step_id >= HISTORY_PRUNE_MIN_STEP {
                (c.assistant_messages as f64 * HISTORY_PRUNE_FRAC).round() as usize
            } else {
                0
            };
    }
}

// ---------------------------------------------------------------------------
// Waste candidate extraction (Rust supplies structured candidates → LLM judges)
// ---------------------------------------------------------------------------

/// Total context tokens (prompt_tokens) of one step.
fn ctx_total(c: &LlmCall) -> usize {
    c.system_prompt
        + c.skill_definitions
        + c.tool_definitions
        + c.user_messages
        + c.assistant_messages
        + c.tool_results
        + c.injected_context
}

/// Compute playbook M-class ratio metrics from the replay model (pure Rust).
/// These drive candidate admission and are handed to every strategy prompt.
fn compute_ratio_metrics(cost: &CostStats) -> CostRatioMetrics {
    let calls = &cost.calls;
    if calls.is_empty() {
        return CostRatioMetrics::default();
    }
    let total_input: usize = calls.iter().map(ctx_total).sum();
    let total_output: usize = calls.iter().map(|c| c.output_tokens).sum();
    let share = |part: usize, whole: usize| {
        if whole > 0 {
            part as f64 / whole as f64
        } else {
            0.0
        }
    };

    // M1: static prefix replayed every step / billed input.
    let static_sum: usize = calls
        .iter()
        .map(|c| c.system_prompt + c.skill_definitions + c.tool_definitions)
        .sum();

    // M3 uses billing truth only; None when the trajectory carries no usage.
    let m3_cache_hit_rate = if cost.total_real_input_tok > 0 {
        Some(cost.total_real_cached_tok as f64 / cost.total_real_input_tok as f64)
    } else {
        None
    };

    // M7: replayed history (user + assistant + tool results) / step input, peak.
    let m7_history_peak_share = calls
        .iter()
        .map(|c| {
            share(
                c.user_messages + c.assistant_messages + c.tool_results,
                ctx_total(c),
            )
        })
        .fold(0.0, f64::max);

    // M14 via the char breakdown — thinking is output-side, chars are a fair proxy.
    let seg_chars = |label: &str| {
        cost.breakdown
            .iter()
            .find(|s| s.label == label)
            .map(|s| s.chars)
            .unwrap_or(0)
    };
    let thinking_chars = seg_chars("思考");
    let text_chars = seg_chars("回复正文");
    let m14_thinking_ratio = if text_chars > 0 {
        thinking_chars as f64 / text_chars as f64
    } else if thinking_chars > 0 {
        99.0 // all thinking, no body text — capped instead of infinity
    } else {
        0.0
    };

    // M15: tool-call steps / all steps (label falls back to "text-only").
    let tool_steps = calls.iter().filter(|c| c.label != "text-only").count();

    // M16: retry/backtrack churn (full turn incl. replay) / total bill.
    let churn: usize = calls
        .iter()
        .filter(|c| c.removable_turn)
        .map(|c| ctx_total(c) + c.output_tokens)
        .sum();

    CostRatioMetrics {
        m1_prefix_share: share(static_sum, total_input),
        m3_cache_hit_rate,
        m7_history_peak_share,
        m14_thinking_ratio,
        m15_tool_step_share: share(tool_steps, calls.len()),
        m16_churn_share: share(churn, total_input + total_output),
    }
}

/// Aggregate per-step replay model into a headroom summary (token-based only).
/// USD savings are not computed — pricing varies too much across models/providers.
fn compute_headroom(calls: &[LlmCall]) -> CostHeadroom {
    if calls.is_empty() {
        return CostHeadroom::default();
    }

    let payload_deletable_tok = calls
        .iter()
        .map(|c| c.history_prunable + c.trimmable + c.prunable)
        .sum::<usize>();
    let payload_cacheable_tok = calls.iter().map(|c| c.cacheable).sum::<usize>();

    // Caching is a price discount, not deletion: only the part not already
    // served from cache can still save, and it saves (1 − cached price) per
    // token. Counting raw `cacheable` at face value showed "98% optimizable"
    // on trajectories that were already hitting 90% cache.
    let effective_cacheable_save = calls
        .iter()
        .map(|c| {
            let already_cached = c.real_cached_tokens.unwrap_or(0) as usize;
            let incremental = c.cacheable.saturating_sub(already_cached);
            (incremental as f64 * (1.0 - CACHED_PRICE_RATIO)).round() as usize
        })
        .sum::<usize>();

    let orch_savable_tok = calls
        .iter()
        .filter(|c| c.removable_turn)
        .map(|c| ctx_total(c) + c.output_tokens)
        .sum::<usize>();

    let total_input_tok = calls.iter().map(ctx_total).sum::<usize>();
    let total_output_tok = calls.iter().map(|c| c.output_tokens).sum::<usize>();

    let total_save_tok = payload_deletable_tok + effective_cacheable_save + orch_savable_tok;
    let pct = if total_input_tok + total_output_tok > 0 {
        // The layers overlap — a removable turn's whole context is counted by
        // the orchestration layer while its assistant/tool bytes are also part
        // of the payload layers — so the sum can exceed the total it is divided
        // by. Saturate at 100: the field reports a share of the total cost.
        ((total_save_tok as f64 / (total_input_tok + total_output_tok) as f64) * 100.0).min(100.0)
    } else {
        0.0
    };

    CostHeadroom {
        payload_deletable_tok,
        payload_cacheable_tok,
        orch_savable_tok,
        total_input_tok,
        total_output_tok,
        pct,
        headroom_compressed_tok: 0,
        headroom_save_pct: 0.0,
    }
}

/// UTF-8 safe truncation to `n` chars, collapsing newlines for compactness.
fn trunc(s: &str, n: usize) -> String {
    let flat: String = s.split_whitespace().collect::<Vec<_>>().join(" ");
    if flat.chars().count() > n {
        format!("{}…", flat.chars().take(n).collect::<String>())
    } else {
        flat
    }
}

/// Whether a tool call command looks like a backtrack / dead-end reversal.
/// Branch creation (`git checkout -b`/`-B`; `-B` folds to `-b` in the
/// lowercase) discards nothing — it is forward progress, so it stays out
/// even though it contains "git checkout".
///
/// Reading the stash is the same kind of no-op: `git stash list` and
/// `git stash show` only report what is stashed, so they stay out too, while
/// the forms that change the working tree (`git stash`, `pop`, `drop`, …)
/// remain backtracks.
///
/// `git switch` is git 2.23's spelling of `git checkout <branch>`; without
/// this arm the same branch move goes uncounted when the agent spells it
/// the modern way. Branch creation keeps the -b exemption by its modern
/// spelling too.
fn is_backtrack_cmd(cmd: &str) -> bool {
    let c = cmd.to_lowercase();
    let checkout = c.contains("git checkout") && !c.contains("git checkout -b");
    let switch = c.contains("git switch")
        && !c.contains("git switch -c")
        && !c.contains("git switch --create");
    let stash =
        c.contains("git stash") && !c.contains("git stash list") && !c.contains("git stash show");
    [
        "git reset",
        "git revert",
        "git restore",
        "git clean",
        "回退",
        "撤销",
    ]
    .iter()
    .any(|k| c.contains(k))
        || checkout
        || switch
        || stash
}

// ---------------------------------------------------------------------------
// 轮次账本 (turn ledger) — 预防型场景的输入与唯一步号口径
// ---------------------------------------------------------------------------

/// Tools whose target file identifies the artifact a turn produced.
///
/// The single write-tool set for the crate: the turn ledger's rework targets
/// (`write_targets`) and the accuracy coverage evidence
/// (`requirement_check::aggregate_files_touched`) must agree, or edits made with
/// a name one of them misses vanish from that consumer.
const WRITE_TOOLS: &[&str] = &[
    "write",
    "edit",
    "multiedit",
    "notebookedit",
    "str_replace_editor",
    "create_file",
    "apply_patch",
    "writefile",
    "editfile",
];

/// Above this turn count the ledger switches to short heads to stay in context.
const LEDGER_COMPACT_ABOVE: usize = 300;
/// Error / user message head length in the rendered ledger (full mode).
const LEDGER_HEAD_CHARS: usize = 80;
/// Error / user message head length in the rendered ledger (compact mode).
const LEDGER_HEAD_CHARS_COMPACT: usize = 40;

/// Whether a tool name writes an artifact (identifies rework targets).
pub(crate) fn is_write_tool(name: &str) -> bool {
    WRITE_TOOLS.contains(&name.to_lowercase().as_str())
}

/// The files a call writes to, if it is a write-like tool.
fn write_targets(call: &crate::atif::AtifToolCall) -> Vec<String> {
    if !is_write_tool(&call.display_name()) {
        return Vec::new();
    }
    crate::trace::file_targets(call)
}

/// Collapse digit runs to `N` so that line numbers, ports, timestamps and
/// retry counters do not split one recurring action into many signatures.
fn mask_digits(raw: &str) -> String {
    let mut out = String::with_capacity(raw.len());
    let mut in_digits = false;
    for ch in raw.chars() {
        if ch.is_ascii_digit() {
            if !in_digits {
                out.push('N');
                in_digits = true;
            }
        } else {
            in_digits = false;
            out.push(ch);
        }
    }
    out
}

/// Whether a command token looks like a filesystem path (→ masked as `<path>`).
fn looks_like_path(token: &str) -> bool {
    let t = token.trim_matches(|c| c == '"' || c == '\'');
    t.contains('/') || (t.contains('.') && !t.starts_with('-') && !t.ends_with('.'))
}

/// Normalize a shell command into an action signature: first pipeline segment,
/// path arguments masked, digits masked. `rg foo src/a.rs` and `rg foo src/b.rs`
/// collapse to one signature, while `cargo test` stays distinct from `cargo build`.
fn normalize_cmd(cmd: &str) -> String {
    let segments: Vec<&str> = cmd
        .split("&&")
        .flat_map(|s| s.split("||"))
        .flat_map(|s| s.split('|'))
        .flat_map(|s| s.split(';'))
        .collect();
    // A leading `cd <dir>` only locates the working tree; the action identity
    // lives in the command after it. Taking the first segment verbatim merged
    // every `cd /repo && …` call into one `cd <path>` signature — exactly the
    // collapse of distinct actions the axis is documented to avoid.
    let mut index = 0;
    while segments[index]
        .split_whitespace()
        .next()
        .is_some_and(|token| token.eq_ignore_ascii_case("cd"))
        && index + 1 < segments.len()
    {
        index += 1;
    }
    let head = segments[index];
    let masked: Vec<String> = head
        .split_whitespace()
        .take(6)
        .map(|tok| {
            if looks_like_path(tok) {
                "<path>".to_string()
            } else {
                mask_digits(tok)
            }
        })
        .collect();
    trunc(&masked.join(" "), 60)
}

/// Stable action signature for one tool call —— the axis along which the LLM
/// sees a pitfall recur. Normalization is what makes non-adjacent recurrence
/// visible; comparing raw command strings only catches back-to-back spinning.
pub(crate) fn normalize_action_sig(call: &crate::atif::AtifToolCall) -> String {
    let tool = call.display_name();
    let args = &call.arguments;
    if let Some(cmd) = crate::tool_command::from_arguments(args) {
        return format!("{tool}:{}", normalize_cmd(&cmd));
    }
    let target = [
        "file_path",
        "filePath",
        "path",
        "notebook_path",
        "pattern",
        "url",
    ]
    .iter()
    .find_map(|k| args.get(k).and_then(|v| v.as_str()));
    match target {
        Some(t) => format!("{tool}:{}", trunc(&mask_digits(t), 60)),
        None => tool,
    }
}

/// Head+tail truncation for error text: Go/Rust error chains put the root
/// cause last ("… Client.Timeout exceeded"), so a head-only cut hides exactly
/// the part that separates a transient fault from a real pitfall.
fn trunc_head_tail(raw: &str, head_chars: usize, tail_chars: usize) -> String {
    let total: Vec<char> = raw.chars().collect();
    if total.len() <= head_chars + tail_chars {
        return raw.to_string();
    }
    let head: String = total[..head_chars].iter().collect();
    let tail: String = total[total.len() - tail_chars..].iter().collect();
    format!("{head}…{tail}")
}

/// Build the 轮次账本: one structured row per agent turn, **unfiltered**.
///
/// Deciding which turns were wasted is a semantic call
/// (`prompts/waste_detour.md`);
/// filtering here would cap recall at whatever keywords Rust knows about. Rust
/// only supplies the structure and, later, the token math behind the verdict.
pub(crate) fn build_turn_ledger(
    cost: &CostStats,
    trajectory: &AtifTrajectory,
) -> Vec<TurnLedgerRow> {
    let mut rows: Vec<TurnLedgerRow> = Vec::new();
    let mut pending_user: Option<String> = None;
    let mut turn: usize = 0;

    for step in &trajectory.steps {
        if step.is_copied_context == Some(true) {
            continue;
        }
        match step.source.as_str() {
            "agent" => {
                let tokens = cost
                    .calls
                    .iter()
                    .find(|c| c.step_id == turn)
                    .map(|c| ctx_total(c) + c.output_tokens)
                    .unwrap_or(0);

                let err = step
                    .results()
                    .iter()
                    .find(|r| observation_result_is_error(r));
                let files: Vec<String> = step.calls().iter().flat_map(write_targets).collect();
                let backtrack = step.calls().iter().any(|c| {
                    crate::tool_command::from_arguments(&c.arguments)
                        .as_deref()
                        .is_some_and(is_backtrack_cmd)
                });
                let action_sig = step
                    .calls()
                    .first()
                    .map(normalize_action_sig)
                    .unwrap_or_else(|| "text-only".to_string());

                let user_head = pending_user.take();
                rows.push(TurnLedgerRow {
                    turn,
                    action_sig,
                    is_error: err.is_some(),
                    err_head: err
                        .map(|r| trunc_head_tail(r.content.as_deref().unwrap_or(""), 40, 60))
                        .unwrap_or_default(),
                    files,
                    tokens,
                    after_user: user_head.is_some(),
                    user_head: user_head.unwrap_or_default(),
                    backtrack,
                    say_head: trunc(step.message.as_deref().unwrap_or(""), LEDGER_HEAD_CHARS),
                });
                turn += 1;
            }
            "user" => {
                pending_user = Some(trunc(
                    step.message.as_deref().unwrap_or(""),
                    LEDGER_HEAD_CHARS,
                ));
            }
            _ => {}
        }
    }
    rows
}

/// Render the ledger for a prompt. Rows are never dropped or windowed —— a
/// pitfall recurring across a window boundary is exactly what must stay
/// visible, so long trajectories shorten the text heads instead.
pub(crate) fn render_ledger(rows: &[TurnLedgerRow]) -> String {
    let head_max = if rows.len() > LEDGER_COMPACT_ABOVE {
        LEDGER_HEAD_CHARS_COMPACT
    } else {
        LEDGER_HEAD_CHARS
    };
    let mut out = String::new();
    for r in rows {
        out.push_str(&format!(
            "T{} | {} | {} tok",
            r.turn, r.action_sig, r.tokens
        ));
        if r.is_error {
            // err_head is already head+tail bounded at build time; a second
            // head-only cut here would drop the tail that carries the root
            // cause (timeout / rate-limit markers).
            out.push_str(&format!(" | ERR: {}", r.err_head));
        }
        if !r.files.is_empty() {
            out.push_str(&format!(" | FILES: {}", r.files.join(",")));
        }
        if r.backtrack {
            out.push_str(" | BACKTRACK");
        }
        if r.after_user {
            out.push_str(&format!(" | USER→: {}", trunc(&r.user_head, head_max)));
        }
        if !r.say_head.is_empty() {
            out.push_str(&format!(" | SAYS: {}", trunc(&r.say_head, head_max)));
        }
        out.push('\n');
    }
    out
}

/// Sum the billing-caliber tokens of the given turns, ignoring turns that do
/// not exist —— verdict step references are model output and must be validated.
pub(crate) fn ledger_tokens_for(rows: &[TurnLedgerRow], turns: &[usize]) -> (usize, Vec<usize>) {
    let mut valid: Vec<usize> = turns
        .iter()
        .filter(|t| rows.iter().any(|r| r.turn == **t))
        .copied()
        .collect();
    valid.sort_unstable();
    valid.dedup();
    let tokens = valid
        .iter()
        .filter_map(|t| rows.iter().find(|r| r.turn == *t))
        .map(|r| r.tokens)
        .sum();
    (tokens, valid)
}

/// Convert a char count to estimated tokens (used for system region injection).
fn estimate_tokens_from_chars(chars: usize) -> usize {
    // Conservative: treat all as Latin (4 chars/tok) — system prompts are mostly code/English.
    (chars as f64 / 4.0).round() as usize
}

/// Build the structured waste candidates for a trajectory. Pure computation:
/// groups the trajectory into per-sub-type candidates with billing-caliber
/// `potential_save_tokens` and short evidence, ready for LLM judgment.
pub fn extract_waste_candidates(trajectory: &AtifTrajectory) -> Result<WasteCandidateSet> {
    let cost = compute_cost(trajectory)?;
    extract_waste_candidates_from(&cost, trajectory)
}

/// Build waste candidates from pre-computed cost stats and the trajectory.
/// This avoids redundant computation when called together with `compute_cost`.
pub(crate) fn extract_waste_candidates_from(
    cost: &CostStats,
    trajectory: &AtifTrajectory,
) -> Result<WasteCandidateSet> {
    let calls = &cost.calls;
    if calls.is_empty() {
        return Ok(WasteCandidateSet::default());
    }

    // Degraded capture: the assistant side is missing, so neither payload nor
    // prevention judgments have the evidence they claim to rest on. Reporting
    // "no waste" here would read as a clean trajectory; reporting waste from
    // user/system bytes alone would be a fabricated verdict. Emit nothing and
    // let the caller surface the data gap instead.
    if is_content_degraded(trajectory) {
        tracing::warn!(
            "Cost: trajectory assistant side is degraded (empty agent steps), skipping waste candidates"
        );
        return Ok(WasteCandidateSet {
            model: cost.model.clone(),
            total_steps: calls.len(),
            ..Default::default()
        });
    }

    let total_steps = calls.len();
    let total_output_tokens: usize = calls.iter().map(|c| c.output_tokens).sum();
    let total_input_tokens: usize = calls.iter().map(ctx_total).sum();

    // Aggregates from the replay model (billing caliber, incl. replay).
    let hist_tok: usize = calls.iter().map(|c| c.history_prunable).sum();
    let trim_tok: usize = calls.iter().map(|c| c.trimmable).sum();
    let cache_tok: usize = calls.iter().map(|c| c.cacheable).sum();

    // Peak accumulated assistant history.
    let (mut peak_hist, mut peak_hist_step) = (0usize, 0usize);
    for (i, c) in calls.iter().enumerate() {
        if c.assistant_messages > peak_hist {
            peak_hist = c.assistant_messages;
            peak_hist_step = i;
        }
    }

    // Second pass over ATIF steps for evidence: tool outputs and large user
    // inputs. The agent-step ordinal is the replay step index. (Backtrack
    // signals live in the turn ledger, keyed by the same ordinal.)
    // (step, name, tokens, snippet, replays)
    let mut tool_outputs: Vec<(usize, String, usize, String, usize)> = Vec::new();
    // (first replay turn, replays, tokens, snippet)
    let mut user_inputs: Vec<(usize, usize, usize, String)> = Vec::new();

    let mut turn_idx: i64 = -1;
    for step in &trajectory.steps {
        if step.is_copied_context == Some(true) {
            continue;
        }
        match step.source.as_str() {
            "agent" => {
                turn_idx += 1;
                let step_no = turn_idx.max(0) as usize;
                for (k, result) in step.results().iter().enumerate() {
                    let text = result.content.as_deref().unwrap_or("");
                    let toks = estimate_tokens(text);
                    if toks >= TOOL_TRIM_MIN {
                        let name = result
                            .source_call_id
                            .as_deref()
                            .and_then(|id| {
                                let owner = agentsight_atif::resolve_call_id(
                                    id,
                                    step.calls().iter().map(|call| call.tool_call_id.as_str()),
                                )?;
                                step.calls()
                                    .iter()
                                    .find(|call| call.tool_call_id == owner)
                                    .map(|call| call.function_name.clone())
                            })
                            .or_else(|| {
                                // Positional pairing is only for documents whose
                                // results carry no ids at all (the same rule
                                // `collect_tool_calls_with` applies). Falling
                                // back whenever the id misses would blame the
                                // first tool of the step for a sibling's output
                                // and feed that name into the candidate's facts.
                                step.results()
                                    .iter()
                                    .all(|r| r.source_call_id.is_none())
                                    .then(|| step.calls().get(k))
                                    .flatten()
                                    .map(|c| c.function_name.clone())
                            })
                            .unwrap_or_else(|| "unknown".to_string());
                        tool_outputs.push((
                            step_no,
                            name,
                            toks,
                            trunc(text, SNIPPET_CHARS),
                            total_steps.saturating_sub(step_no + 1),
                        ));
                    }
                }
            }
            "user" => {
                let text = step.message.as_deref().unwrap_or("");
                let toks = estimate_tokens(text);
                if toks >= USER_LARGE_MIN {
                    // The message arrives after turn_idx + 1 agent turns have
                    // finished, so it enters the context of the turns that
                    // follow - never the turn that completed before it was
                    // sent. turn_idx is -1 before the first agent step, hence
                    // the +1: a leading message is replayed by every turn.
                    let first_replay_turn = (turn_idx + 1) as usize;
                    if first_replay_turn < total_steps {
                        let replays = total_steps - first_replay_turn;
                        user_inputs.push((
                            first_replay_turn,
                            replays,
                            toks,
                            trunc(text, SNIPPET_CHARS),
                        ));
                    }
                }
            }
            _ => {}
        }
        if !step.is_agent() {
            let first_replay = (turn_idx + 1) as usize;
            for result in step.results() {
                let text = result.content.as_deref().unwrap_or("");
                let tokens = estimate_tokens(text);
                if tokens >= TOOL_TRIM_MIN && first_replay < total_steps {
                    tool_outputs.push((
                        first_replay,
                        "replayed context".into(),
                        tokens,
                        trunc(text, SNIPPET_CHARS),
                        total_steps - first_replay,
                    ));
                }
            }
        }
    }
    tool_outputs.sort_by_key(|out| std::cmp::Reverse((out.2 * out.4, out.2)));

    // Agent-first: Rust only computes ratio metrics as evidence; every candidate
    // with underlying data goes to the LLM, which checks the admission criteria
    // itself against the metrics block in its prompt.
    let metrics = compute_ratio_metrics(cost);
    let total_billed = total_input_tokens + total_output_tokens;
    let bill_share = |tok: usize| {
        if total_billed > 0 {
            tok as f64 / total_billed as f64
        } else {
            0.0
        }
    };

    let mut candidates: Vec<WasteCandidate> = Vec::new();

    // ── 上下文臃肿 ──

    // 前缀缓存 (playbook #1): savings are a price discount — the share of the
    // replayed prefix NOT already served from cache × (1 − cached price), the
    // same correction compute_headroom applies; counting the raw cacheable
    // sum advertised near-full savings on trajectories already hitting ~90%
    // cache. 判据直接给命中率序列（对齐 perf 的 prefix_cache）：持续为零/偏低
    // 即未在享受缓存；无 usage 本身就是"可能未开启 caching"的信号。
    let incremental_cache_tok: usize = calls
        .iter()
        .map(|c| {
            c.cacheable
                .saturating_sub(c.real_cached_tokens.unwrap_or(0) as usize)
        })
        .sum();
    let cache_save = (incremental_cache_tok as f64 * (1.0 - CACHED_PRICE_RATIO)).round() as usize;
    if cache_tok > 0 {
        let hit_seq: Vec<String> = calls
            .iter()
            .filter_map(|c| match c.real_prompt_tokens {
                Some(p) if p > 0 => Some(format!(
                    "{:.0}%",
                    c.real_cached_tokens.unwrap_or(0) as f64 / p as f64 * 100.0
                )),
                _ => None,
            })
            .take(20)
            .collect();
        let hit_desc = if hit_seq.is_empty() {
            "无 usage 数据（可能未开启 prompt caching，这本身即适用信号）".to_string()
        } else {
            format!("每步命中率 [{}]", hit_seq.join(", "))
        };
        candidates.push(WasteCandidate {
            id: "fixed_overhead".into(),
            category: "上下文臃肿".into(),
            subtype: "固定开销".into(),
            optimization: "前缀缓存".into(),
            potential_save_tokens: cache_save,
            discount: true,
            save_share: bill_share(cache_save),
            savings_kind: "折价".into(),
            steps: vec![],
            facts: format!(
                "总体缓存命中率 {}；{}；静态前缀每步约 {} tok，{} 步逐轮重发",
                match metrics.m3_cache_hit_rate {
                    Some(v) => format!("{:.0}% (M3)", v * 100.0),
                    None => "未知".to_string(),
                },
                hit_desc,
                cache_tok / total_steps.max(1),
                total_steps
            ),
            snippet: String::new(),
        });
    }

    // 历史消息裁剪 (playbook #5): 判据直接给每步历史占比序列；
    // M8 旧内容引用率交由 LLM 判断。
    if hist_tok > 0 {
        let hist_seq: Vec<String> = calls
            .iter()
            .take(20)
            .map(|c| {
                format!(
                    "{:.0}%",
                    c.assistant_messages as f64 / ctx_total(c).max(1) as f64 * 100.0
                )
            })
            .collect();
        candidates.push(WasteCandidate {
            id: "history".into(),
            category: "上下文臃肿".into(),
            subtype: "历史消息".into(),
            optimization: "历史消息裁剪".into(),
            potential_save_tokens: hist_tok,
            discount: false,
            save_share: bill_share(hist_tok),
            savings_kind: "可省".into(),
            steps: vec![peak_hist_step],
            facts: format!(
                "每步历史占比 [{}]；峰值 {:.0}% (M7)，{} tok (step {})，O(n) 累积并逐轮重放",
                hist_seq.join(", "),
                metrics.m7_history_peak_share * 100.0,
                peak_hist,
                peak_hist_step
            ),
            snippet: String::new(),
        });
    }

    // 工具输出截断 (playbook #7): 单条 M9 与 S1 死重占比均由 LLM 对照指标判断。
    if trim_tok > 0 && !tool_outputs.is_empty() {
        let steps: Vec<usize> = tool_outputs
            .iter()
            .take(EVIDENCE_TOP_N)
            .map(|t| t.0)
            .collect();
        let facts = tool_outputs
            .iter()
            .take(EVIDENCE_TOP_N)
            .map(|(s, n, tk, _, _)| format!("step {} {} {} tok", s, n, fmt_k(*tk)))
            .collect::<Vec<_>>()
            .join("；");
        let top_m9 = tool_outputs
            .first()
            .map(|(_, _, toks, _, replays)| bill_share(toks * replays))
            .unwrap_or(0.0);
        candidates.push(WasteCandidate {
            id: "tool_output".into(),
            category: "上下文臃肿".into(),
            subtype: "工具输出多".into(),
            optimization: "工具输出截断".into(),
            potential_save_tokens: trim_tok,
            discount: false,
            save_share: bill_share(trim_tok),
            savings_kind: "可省".into(),
            steps,
            facts: format!(
                "最大单条 M9 重放占比 {:.0}%；超长工具返回 top{}：{}",
                top_m9 * 100.0,
                tool_outputs.len().min(EVIDENCE_TOP_N),
                facts
            ),
            snippet: tool_outputs
                .first()
                .map(|t| t.3.clone())
                .unwrap_or_default(),
        });
    }

    // 动态注入裁剪 (playbook #4) removed: injected_context was never captured
    // from raw trajectories (hardcoded 0), so the candidate could not fire and the
    // strategy carried no practical value. Re-add only if injection markers
    // (<system-reminder> etc.) get parsed out of user messages.

    // 提示词压缩 (playbook #11): 单条 M13 重放占比由 LLM 对照指标判断。
    if !user_inputs.is_empty() {
        let up_potential: usize = user_inputs
            .iter()
            .map(|(_, replays, t, _)| {
                ((*t as f64) * PROMPT_COMPRESS_FRAC * *replays as f64).round() as usize
            })
            .sum();
        let steps: Vec<usize> = user_inputs.iter().map(|u| u.0).collect();
        let top_m13 = user_inputs
            .iter()
            .map(|(_, replays, t, _)| bill_share(t * *replays))
            .fold(0.0, f64::max);
        candidates.push(WasteCandidate {
            id: "user_prompt".into(),
            category: "上下文臃肿".into(),
            subtype: "用户提示词".into(),
            optimization: "提示词压缩".into(),
            potential_save_tokens: up_potential,
            discount: false,
            save_share: bill_share(up_potential),
            savings_kind: "可省".into(),
            steps,
            facts: format!(
                "{} 段超长用户输入（最大 {} tok），最大单条 M13 重放占比 {:.0}%",
                user_inputs.len(),
                fmt_k(user_inputs.iter().map(|u| u.2).max().unwrap_or(0)),
                top_m13 * 100.0
            ),
            snippet: user_inputs.first().map(|u| u.3.clone()).unwrap_or_default(),
        });
    }

    // 推理预算调低 (playbook #12) removed: M14 is a chars-based proxy (no
    // per-step thinking tokens), the S3 difficulty judgment is subjective, and
    // lowering reasoning effort risks accuracy for a one-off (non-replayed)
    // output cost — evidence too weak for an actionable verdict. Thinking share
    // stays observable in the breakdown and findings.

    // ── 减轮次浪费（预防性节省：防下次会话复发，非本次可回收）──
    //
    // 弯路 replaces the former 试错型/返工型 pair. Direction-level detours
    // (wrong hypothesis pursued for many turns) leave no error/backtrack
    // signature at all, so any structural gate here caps recall at zero for
    // exactly the biggest waste class. Rust therefore only requires that the
    // trajectory is long enough to contain a reportable segment
    // (MIN_DETOUR_TURNS) and hands the whole ledger — including the SAYS
    // narration column — over for the semantic judgment.
    let ledger = build_turn_ledger(cost, trajectory);

    // Structure facts are advisory context for the prompt, not a gate.
    let has_repeat = {
        let mut seen: HashMap<&str, usize> = HashMap::new();
        for r in ledger.iter().filter(|r| r.action_sig != "text-only") {
            *seen.entry(r.action_sig.as_str()).or_insert(0) += 1;
        }
        seen.values().any(|n| *n > 1)
    };

    // Upper bound for ordering only — the reported saving is summed from the
    // ledger over the turns the LLM points at (see cost::llm).
    let prevention_ceiling: usize = ledger
        .iter()
        .filter(|r| r.is_error || r.backtrack || r.after_user)
        .map(|r| r.tokens)
        .sum();

    if total_steps >= MIN_DETOUR_TURNS {
        candidates.push(WasteCandidate {
            id: "detour".into(),
            category: "减轮次浪费".into(),
            subtype: "弯路".into(),
            optimization: "归因并沉淀修复方案".into(),
            potential_save_tokens: prevention_ceiling,
            discount: false,
            save_share: bill_share(prevention_ceiling),
            savings_kind: "预防".into(),
            steps: ledger
                .iter()
                .filter(|r| r.is_error || r.backtrack)
                .map(|r| r.turn)
                .collect(),
            facts: format!(
                "{} 轮报错，{} 处回退，重复动作签名{}；M16 空转账单占比 {:.0}%",
                ledger.iter().filter(|r| r.is_error).count(),
                ledger.iter().filter(|r| r.backtrack).count(),
                if has_repeat { "存在" } else { "无" },
                metrics.m16_churn_share * 100.0
            ),
            snippet: String::new(),
        });
    }

    // TODO(#opt-model-routing): 模型路由 (playbook #13) — M15 is computed, but
    // "routable steps have low M14" needs per-step thinking tokens; deferred
    // until those exist.

    // Agent-first: no pre-filtering — rank by expected bill-share so the biggest
    // savings surface first; the 3% noise line is cited in the prompt for the
    // LLM to weigh and enforced only in cache-discount arbitration.
    candidates.sort_by(|a, b| {
        b.save_share
            .partial_cmp(&a.save_share)
            .unwrap_or(std::cmp::Ordering::Equal)
    });

    Ok(WasteCandidateSet {
        model: cost.model.clone(),
        total_steps,
        total_input_tokens,
        total_output_tokens,
        metrics,
        candidates,
        ledger,
    })
}

/// Compact token formatter for facts strings (e.g. 3.4k).
fn fmt_k(n: usize) -> String {
    if n >= 1000 {
        format!("{:.1}k", n as f64 / 1000.0)
    } else {
        n.to_string()
    }
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn traj(steps_json: &str) -> AtifTrajectory {
        AtifTrajectory::from_json(&format!(
            r#"{{"schema_version":"ATIF-v1.6","session_id":"s1",
                "agent":{{"name":"a","version":"1","model_name":"claude-x"}},"steps":{steps_json}}}"#
        ))
        .unwrap()
    }

    /// The field documents itself as "percentage of total cost (0..100)". The
    /// orchestration layer counts a removable turn's whole context (input +
    /// output) while the payload layers count parts of that same context, so
    /// the sum can pass the total it is divided by.
    #[test]
    fn headroom_percentage_stays_within_its_documented_range() {
        let mut steps = String::from(r#"{"step_id":1,"source":"user","message":"go"}"#);
        for i in 2..=11u32 {
            steps.push_str(&format!(
                r#",{{"step_id":{i},"source":"agent",
                    "metrics":{{"prompt_tokens":6000,"completion_tokens":500}},
                    "tool_calls":[{{"tool_call_id":"c{i}","function_name":"Bash","arguments":{{"command":"ls -la"}}}}],
                    "observation":{{"results":[{{"source_call_id":"c{i}","extra":{{"is_error":true}},"content":"{}"}}]}}}}"#,
                "a".repeat(400)
            ));
        }
        steps.push_str(r#",{"step_id":12,"source":"agent","message":"done"}"#);

        let cost = compute_cost(&traj(&format!("[{steps}]"))).unwrap();
        assert!(
            cost.headroom.pct > 0.0 && cost.headroom.pct <= 100.0,
            "pct {} is outside the documented 0..100 range",
            cost.headroom.pct
        );
    }

    /// Replay model: per-step categories must accumulate monotonically.
    #[test]
    fn test_replay_monotonic() {
        let cost = compute_cost(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"review this"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"ls"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"a\nb\nc"}]}},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:05.000Z","message":"done"}
        ]"#,
        ))
        .unwrap();
        assert_eq!(cost.calls.len(), 2);
        // Step 0 sees no prior assistant/tool history; step 1 sees step 0's output + the tool result.
        assert_eq!(cost.calls[0].assistant_messages, 0);
        assert!(cost.calls[1].assistant_messages >= cost.calls[0].assistant_messages);
        assert!(cost.calls[1].tool_results > 0);
        assert_eq!(cost.calls[0].label, "Bash");
        assert_eq!(cost.calls[1].label, "text-only");
        assert_eq!(cost.model, "claude-x");
    }

    #[test]
    fn test_empty_trajectory() {
        let cost = compute_cost(&traj("[]")).unwrap();
        assert_eq!(cost.total_events, 0);
        assert_eq!(cost.total_chars, 0);
        assert!(cost.breakdown.is_empty());
    }

    #[test]
    fn redundant_calls_break_count_ties_by_signature() {
        // Two tools called the same number of times: the counts map is a
        // HashMap, whose iteration order is randomized per map instance, so a
        // count-only sort could list the waste table in either order.
        let mut steps = String::new();
        for (id, name, cmd) in [
            ("c1", "Bash", "ls -la /tmp"),
            ("c2", "Bash", "ls -la /tmp"),
            ("c3", "Bash", "ls -la /tmp"),
            ("c4", "Grep", "pattern TODO"),
            ("c5", "Grep", "pattern TODO"),
            ("c6", "Grep", "pattern TODO"),
        ] {
            steps.push_str(&format!(
                r#",{{"step_id":0,"source":"agent","tool_calls":[{{"tool_call_id":"{id}","function_name":"{name}","arguments":{{"command":"{cmd}"}}}}]}}"#
            ));
        }
        let t = traj(&format!(
            r#"[{{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"}}{steps}]"#
        ));

        let first: Vec<String> = compute_cost(&t)
            .unwrap()
            .redundant_calls
            .iter()
            .map(|g| g.name.clone())
            .collect();
        assert_eq!(first.len(), 2, "both groups reach the waste table");
        for _ in 0..16 {
            let names: Vec<String> = compute_cost(&t)
                .unwrap()
                .redundant_calls
                .iter()
                .map(|g| g.name.clone())
                .collect();
            assert_eq!(
                names,
                vec!["Bash".to_string(), "Grep".to_string()],
                "a count tie must not follow the map's iteration order"
            );
        }
    }

    #[test]
    fn test_waste_candidates_tool_output() {
        // A big tool return replayed across several steps → tool_output candidate.
        let big = "x ".repeat(6000); // ~3k tokens (latin/4), over the 2k trim threshold
        let t = traj(&format!(
            r#"[
            {{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"}},
            {{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[{{"tool_call_id":"c1","function_name":"Read","arguments":{{"file_path":"/big"}}}}],
             "observation":{{"results":[{{"source_call_id":"c1","content":"{big}"}}]}}}},
            {{"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z","message":"ok"}}
        ]"#
        ));
        let set = extract_waste_candidates(&t).unwrap();
        let tool = set.candidates.iter().find(|c| c.id == "tool_output");
        assert!(
            tool.is_some(),
            "expected tool_output candidate, got {:?}",
            set.candidates.iter().map(|c| &c.id).collect::<Vec<_>>()
        );
        let tool = tool.unwrap();
        assert!(tool.potential_save_tokens > 0);
        assert_eq!(tool.optimization, "工具输出截断");
        assert!(tool.facts.contains("Read"));
        assert!(set.total_input_tokens > 0);
    }

    /// A big observation whose id matches no call (its result never arrived, or
    /// the producer dropped the id) must not borrow the first tool's name: the
    /// name lands in the candidate's facts and in the LLM's evidence.
    #[test]
    fn unmatched_observation_id_does_not_borrow_the_first_tools_name() {
        let big = "x ".repeat(6000);
        let t = traj(&format!(
            r#"[
            {{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"}},
            {{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[
                {{"tool_call_id":"c1","function_name":"Read","arguments":{{"file_path":"/a"}}}},
                {{"tool_call_id":"c2","function_name":"Bash","arguments":{{"command":"ls"}}}}],
             "observation":{{"results":[{{"source_call_id":"c9","content":"{big}"}}]}}}},
            {{"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z","message":"ok"}}
        ]"#
        ));
        let set = extract_waste_candidates(&t).unwrap();
        let tool = set
            .candidates
            .iter()
            .find(|c| c.id == "tool_output")
            .expect("tool_output candidate");
        assert!(
            !tool.facts.contains("Read"),
            "a result whose id matches no call must not inherit the first tool's name: {}",
            tool.facts
        );
        assert!(tool.facts.contains("unknown"), "facts: {}", tool.facts);
    }

    /// Two id-less results pair positionally with the calls, not all with the
    /// first one.
    #[test]
    fn id_less_observations_pair_positionally_not_all_to_the_first_call() {
        let big = "x ".repeat(6000);
        let t = traj(&format!(
            r#"[
            {{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"}},
            {{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[
                {{"tool_call_id":"c1","function_name":"Read","arguments":{{"file_path":"/a"}}}},
                {{"tool_call_id":"c2","function_name":"Bash","arguments":{{"command":"ls"}}}}],
             "observation":{{"results":[{{"content":"{big}"}},{{"content":"{big}"}}]}}}},
            {{"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z","message":"ok"}}
        ]"#
        ));
        let set = extract_waste_candidates(&t).unwrap();
        let tool = set
            .candidates
            .iter()
            .find(|c| c.id == "tool_output")
            .expect("tool_output candidate");
        assert!(
            tool.facts.contains("Read"),
            "first result pairs with the first call: {}",
            tool.facts
        );
        assert!(
            tool.facts.contains("Bash"),
            "second result pairs with the second call: {}",
            tool.facts
        );
    }

    #[test]
    fn test_waste_candidates_empty() {
        let set = extract_waste_candidates(&traj("[]")).unwrap();
        assert!(set.candidates.is_empty());
        assert!(set.ledger.is_empty());
    }

    /// Capture failures leave agent steps as empty shells. Reporting a headroom
    /// percentage off user/system bytes alone reads as a real verdict, so the
    /// degraded case must zero the headroom, flag the gap, and emit no candidates.
    #[test]
    fn degraded_capture_reports_gap_instead_of_headroom() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"system","timestamp":"2026-07-02T06:30:00.000Z","message":"你是一个助手，遵循以下规范……"},
            {"step_id":2,"source":"user","timestamp":"2026-07-02T06:30:01.000Z","message":"帮我改代码"},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z"},
            {"step_id":4,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z"},
            {"step_id":5,"source":"agent","timestamp":"2026-07-02T06:30:04.000Z"}
        ]"#,
        );
        let cost = compute_cost(&t).unwrap();
        assert_eq!(
            cost.headroom.pct, 0.0,
            "degraded input must not claim headroom"
        );
        assert!(
            cost.headroom.total_input_tok > 0,
            "totals must survive: the replayed volume did happen"
        );
        assert!(
            cost.calls
                .iter()
                .all(|c| c.cacheable == 0 && c.trimmable == 0 && !c.removable_turn),
            "per-step savable fields must be zeroed on degraded input"
        );
        assert!(
            cost.findings
                .first()
                .is_some_and(|f| f.html.contains("采集不完整")),
            "degraded input must surface the data gap first"
        );

        let set = extract_waste_candidates(&t).unwrap();
        assert!(
            set.candidates.is_empty(),
            "degraded input must not produce waste candidates, got {:?}",
            set.candidates.iter().map(|c| &c.id).collect::<Vec<_>>()
        );
    }

    /// Prefix caching is a discount on the part *not yet cached*. A trajectory
    /// already served mostly from cache has little left to gain, so its headroom
    /// must stay far below the raw cacheable share.
    #[test]
    fn headroom_discounts_tokens_already_served_from_cache() {
        let mut calls = vec![LlmCall {
            step_id: 0,
            time: "00:00".into(),
            label: "text-only".into(),
            system_prompt: 100_000,
            skill_definitions: 0,
            tool_definitions: 0,
            user_messages: 100,
            assistant_messages: 0,
            tool_results: 0,
            injected_context: 0,
            output_tokens: 200,
            cacheable: 100_000,
            history_prunable: 0,
            trimmable: 0,
            prunable: 0,
            removable_turn: false,
            real_prompt_tokens: Some(100_100),
            real_completion_tokens: Some(200),
            real_cached_tokens: Some(95_000),
        }];
        let hit = compute_headroom(&calls);
        assert!(
            hit.pct < 10.0,
            "already-cached prefix leaves little headroom, got {:.1}%",
            hit.pct
        );

        calls[0].real_cached_tokens = Some(0);
        let miss = compute_headroom(&calls);
        assert!(
            miss.pct > hit.pct,
            "a cold cache must show more headroom than a warm one ({:.1}% vs {:.1}%)",
            miss.pct,
            hit.pct
        );
        assert!(
            miss.pct < 100.0 * (1.0 - CACHED_PRICE_RATIO) + 1.0,
            "caching is a discount, not deletion: {:.1}%",
            miss.pct
        );
    }

    // ── 轮次账本 ──

    fn call(name: &str, args: serde_json::Value) -> crate::atif::AtifToolCall {
        crate::atif::AtifToolCall {
            tool_call_id: "c".into(),
            extra: None,
            function_name: name.into(),
            arguments: args,
        }
    }

    /// The whole point of normalization: the same action on different targets —
    /// or with different line numbers — must collapse to one signature, so a
    /// pitfall recurring far apart is visible. Raw command comparison (the old
    /// `primary_sig`) only caught back-to-back repeats.
    #[test]
    fn action_sig_collapses_paths_and_digits() {
        let a = normalize_action_sig(&call("Bash", json!({"command": "rg parse src/a.rs"})));
        let b = normalize_action_sig(&call("Bash", json!({"command": "rg parse src/b.rs"})));
        assert_eq!(a, b, "path args must collapse");

        let c = normalize_action_sig(&call("Bash", json!({"command": "sed -n 1,80p src/x.rs"})));
        let d = normalize_action_sig(&call("Bash", json!({"command": "sed -n 90,120p src/y.rs"})));
        assert_eq!(c, d, "digit runs must collapse");

        // Subcommands are semantics, not noise — they must stay distinct.
        let test = normalize_action_sig(&call("Bash", json!({"command": "cargo test"})));
        let build = normalize_action_sig(&call("Bash", json!({"command": "cargo build"})));
        assert_ne!(test, build);

        // Only the first pipeline segment matters for the action's identity.
        let piped = normalize_action_sig(&call("Bash", json!({"command": "cargo test | tail -5"})));
        assert_eq!(test, piped);
    }

    /// A leading `cd <dir>` only locates the working tree. The first segment
    /// used to become the whole signature, so `cd /repo && cargo test` and
    /// `cd /repo && cargo build` collapsed into the same `cd <path>` axis —
    /// the exact merge the signature is documented to avoid, and the one that
    /// hid most real recurrence in agent traces where cd-prefixed compounds
    /// are the norm.
    #[test]
    fn action_sig_skips_leading_cd_segments() {
        let test =
            normalize_action_sig(&call("Bash", json!({"command": "cd /repo && cargo test"})));
        let build =
            normalize_action_sig(&call("Bash", json!({"command": "cd /repo && cargo build"})));
        assert_ne!(
            test, build,
            "commands after a leading cd must stay distinct"
        );
        assert_eq!(test, "Bash:cargo test");
        assert_eq!(build, "Bash:cargo build");

        // The directory itself is not part of the action's identity.
        let elsewhere =
            normalize_action_sig(&call("Bash", json!({"command": "cd /other && cargo test"})));
        assert_eq!(test, elsewhere);

        // A bare cd remains its own action.
        let lone = normalize_action_sig(&call("Bash", json!({"command": "cd /repo"})));
        assert_eq!(lone, "Bash:cd <path>");

        // Chained cds still reach the real command, and pipelines keep their
        // first non-cd segment.
        let chained = normalize_action_sig(&call(
            "Bash",
            json!({"command": "cd /a && cd /b && cargo test | tail"}),
        ));
        assert_eq!(chained, test);
    }

    #[test]
    fn action_sig_uses_file_target_for_write_tools() {
        let sig = normalize_action_sig(&call("Edit", json!({"file_path": "src/p.rs"})));
        assert_eq!(sig, "Edit:src/p.rs");
        let camel = normalize_action_sig(&call("Edit", json!({"filePath": "src/q.rs"})));
        assert_eq!(camel, "Edit:src/q.rs");
    }

    #[test]
    fn action_sig_reuses_command_extractor_for_aliases_and_argv() {
        for key in ["command", "cmd", "script"] {
            assert_eq!(
                normalize_action_sig(&call(
                    "exec_command",
                    json!({key: "cd /repo && cargo test"})
                )),
                "exec_command:cargo test"
            );
            assert_eq!(
                normalize_action_sig(&call(
                    "shell",
                    json!({key: ["cargo", "test", "--workspace"]})
                )),
                "shell:cargo test --workspace"
            );
        }
        // Malformed argv or blank commands fall back to target/tool name without panicking.
        for bad in [
            json!({"command": ["cargo", null]}),
            json!({"command": []}),
            json!({"command": "   "}),
        ] {
            assert_eq!(normalize_action_sig(&call("shell", bad)), "shell");
        }
    }

    /// The ledger must cover every agent turn (no filtering), carry the canonical
    /// turn ordinal, and attach the preceding user message to the turn it drove.
    #[test]
    fn ledger_covers_every_turn_with_error_and_user_context() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"命名要用 snake_case"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"cargo test"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"error: cannot find value"}]}},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z",
             "tool_calls":[{"tool_call_id":"c2","function_name":"Write","arguments":{"file_path":"src/p.rs"}}],
             "observation":{"results":[{"source_call_id":"c2","content":"ok"}]}},
            {"step_id":4,"source":"agent","timestamp":"2026-07-02T06:30:05.000Z",
             "tool_calls":[{"tool_call_id":"c3","function_name":"Bash","arguments":{"command":"git reset --hard"}}],
             "observation":{"results":[{"source_call_id":"c3","content":"HEAD is now at abc"}]}}
        ]"#,
        );
        let cost = compute_cost(&t).unwrap();
        let ledger = build_turn_ledger(&cost, &t);

        assert_eq!(ledger.len(), 3, "every agent turn must have a row");
        assert_eq!(
            ledger.iter().map(|r| r.turn).collect::<Vec<_>>(),
            vec![0, 1, 2],
            "turn must be the canonical ordinal, matching LlmCall::step_id"
        );
        assert!(ledger[0].is_error);
        assert!(ledger[0].err_head.contains("error:"));
        assert!(ledger[0].after_user);
        assert!(ledger[0].user_head.contains("snake_case"));
        assert_eq!(ledger[1].files, vec!["src/p.rs".to_string()]);
        assert!(!ledger[1].is_error);
        assert!(ledger[2].backtrack);
        assert!(ledger.iter().all(|r| r.tokens > 0));

        // Rendered form exposes T{n} only — the sole step numbering the prompts see.
        let text = render_ledger(&ledger);
        assert!(text.starts_with("T0 | Bash:cargo test |"));
        assert!(text.contains("| ERR: error:"));
        assert!(text.contains("| FILES: src/p.rs"));
        assert!(text.contains("| BACKTRACK"));
        assert!(text.contains("| USER→: 命名要用 snake_case"));
    }

    /// The structured provider flag must reach the turn ledger the same way it
    /// reaches `PerfStats`: a clean-text failure the producer flagged is still a
    /// failure, and a success that merely mentions an error is not.
    #[test]
    fn ledger_honors_structured_observation_is_error() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"make test"}}],
             "observation":{"results":[{"source_call_id":"c1",
               "content":"make: *** Tool execution aborted, exit status 1",
               "extra":{"is_error":true}}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z",
             "tool_calls":[{"tool_call_id":"c2","function_name":"Bash","arguments":{"command":"true"}}],
             "observation":{"results":[{"source_call_id":"c2",
               "content":"Error: connection reset (recovered, retry succeeded)",
               "extra":{"is_error":false}}]}}
        ]"#,
        );
        let cost = compute_cost(&t).unwrap();
        let ledger = build_turn_ledger(&cost, &t);

        assert!(
            ledger[0].is_error,
            "producer set extra.is_error=true on a clean-text failure, \
             but the ledger dropped it: {ledger:?}"
        );
        assert!(
            !ledger[1].is_error,
            "extra.is_error=false must beat the error-mentioning text"
        );
    }

    /// Flag-less documents keep the text-heuristic fallback.
    #[test]
    fn ledger_keeps_text_heuristic_for_flagless_observations() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"cargo test"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"error: cannot find value"}]}}
        ]"#,
        );
        let cost = compute_cost(&t).unwrap();
        let ledger = build_turn_ledger(&cost, &t);
        assert!(ledger[0].is_error);
    }

    /// `all_calls_errored` feeds `removable_turn`: a failed turn the producer
    /// flagged must not look error-free just because its output text is clean.
    #[test]
    fn removable_turn_honors_structured_observation_is_error() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"make test"}}],
             "observation":{"results":[{"source_call_id":"c1",
               "content":"make: *** Tool execution aborted, exit status 1",
               "extra":{"is_error":true}}]}},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z","message":"done"}
        ]"#,
        );
        let cost = compute_cost(&t).unwrap();
        assert!(
            cost.calls[0].removable_turn,
            "a turn whose every tool call failed must be removable, flag or not"
        );
    }

    /// Model-supplied turn numbers are untrusted input: unknown turns are
    /// dropped rather than silently summed as zero-token rows.
    #[test]
    fn ledger_tokens_ignore_unknown_turns() {
        let rows = vec![
            TurnLedgerRow {
                turn: 0,
                tokens: 100,
                ..Default::default()
            },
            TurnLedgerRow {
                turn: 1,
                tokens: 250,
                ..Default::default()
            },
        ];
        let (tokens, valid) = ledger_tokens_for(&rows, &[1, 1, 7]);
        assert_eq!(tokens, 250);
        assert_eq!(valid, vec![1]);

        let (tokens, valid) = ledger_tokens_for(&rows, &[9]);
        assert_eq!(tokens, 0);
        assert!(valid.is_empty());
    }

    /// The detour candidate fires on any trajectory long enough to contain a
    /// reportable segment — direction-level detours leave no structural
    /// signature, so cleanliness is not a gate. The judgment itself is the LLM's.
    #[test]
    fn test_waste_candidates_detour() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"加个解析器"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Write","arguments":{"file_path":"src/p.rs"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"ok"}]}},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "tool_calls":[{"tool_call_id":"c2","function_name":"Bash","arguments":{"command":"cargo test"}}],
             "observation":{"results":[{"source_call_id":"c2","content":"error: mismatched types"}]}},
            {"step_id":4,"source":"user","timestamp":"2026-07-02T06:30:03.000Z","message":"命名不符合规范"},
            {"step_id":5,"source":"agent","timestamp":"2026-07-02T06:30:04.000Z",
             "tool_calls":[{"tool_call_id":"c3","function_name":"Write","arguments":{"file_path":"src/p.rs"}}],
             "observation":{"results":[{"source_call_id":"c3","content":"ok"}]}},
            {"step_id":6,"source":"agent","timestamp":"2026-07-02T06:30:05.000Z","message":"找到根因了"},
            {"step_id":7,"source":"agent","timestamp":"2026-07-02T06:30:06.000Z",
             "tool_calls":[{"tool_call_id":"c4","function_name":"Bash","arguments":{"command":"cargo test"}}],
             "observation":{"results":[{"source_call_id":"c4","content":"ok"}]}}
        ]"#,
        );
        let set = extract_waste_candidates(&t).unwrap();
        let ids: Vec<&str> = set.candidates.iter().map(|c| c.id.as_str()).collect();
        assert!(ids.contains(&"detour"), "got {ids:?}");
        assert!(!ids.contains(&"trial_error"), "trial_error is retired");
        assert!(!ids.contains(&"rework"), "rework is retired");

        let c = set.candidates.iter().find(|c| c.id == "detour").unwrap();
        assert_eq!(c.savings_kind, "预防");
        assert_eq!(c.category, "减轮次浪费");
        assert_eq!(c.subtype, "弯路");
        assert!(!c.discount);
        assert_eq!(set.ledger.len(), 5);
        // The SAYS narration column carries direction declarations.
        assert!(render_ledger(&set.ledger).contains("SAYS: 找到根因了"));
    }

    /// Below MIN_DETOUR_TURNS a trajectory cannot contain a reportable segment,
    /// so no LLM call is spent on the detour candidate at all.
    #[test]
    fn test_waste_candidates_detour_skipped_when_short() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
             "tool_calls":[{"tool_call_id":"c1","function_name":"Read","arguments":{"file_path":"a.rs"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"ok"}]}},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "tool_calls":[{"tool_call_id":"c2","function_name":"Write","arguments":{"file_path":"b.rs"}}],
             "observation":{"results":[{"source_call_id":"c2","content":"ok"}]}},
            {"step_id":4,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z","message":"still working"},
            {"step_id":5,"source":"agent","timestamp":"2026-07-02T06:30:04.000Z","message":"done"}
        ]"#,
        );
        let set = extract_waste_candidates(&t).unwrap();
        let ids: Vec<&str> = set.candidates.iter().map(|c| c.id.as_str()).collect();
        assert!(!ids.contains(&"detour"), "got {ids:?}");
    }

    /// Oversized user steps must fire the Prompt-Compression candidate.
    #[test]
    fn test_waste_candidates_user_prompt() {
        let big = "x ".repeat(4000); // ~2k tokens, over the 1.5k USER_LARGE_MIN
        let t = traj(&format!(
            r#"[
            {{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"{big}"}},
            {{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"ok"}},
            {{"step_id":3,"source":"user","timestamp":"2026-07-02T06:30:02.000Z","message":"next"}},
            {{"step_id":4,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z","message":"done"}}
        ]"#
        ));
        let set = extract_waste_candidates(&t).unwrap();
        let up = set.candidates.iter().find(|c| c.id == "user_prompt");
        assert!(
            up.is_some(),
            "expected user_prompt candidate, got {:?}",
            set.candidates.iter().map(|c| &c.id).collect::<Vec<_>>()
        );
        let up = up.unwrap();
        assert_eq!(up.optimization, "提示词压缩");
        assert!(up.potential_save_tokens > 0);
        assert!(!up.snippet.is_empty());
    }

    /// Usage metrics: categories calibrated to real prompt total,
    /// output_tokens taken from real completion. `cached > prompt` implies
    /// Anthropic-style exclusive semantics (cache added back).
    #[test]
    fn test_usage_calibration_exclusive_semantics() {
        let cost = compute_cost(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"review this"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "metrics":{"prompt_tokens":100,"completion_tokens":50,"cached_tokens":8000},
             "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"ls"}}],
             "observation":{"results":[{"source_call_id":"c1","content":"a\nb\nc"}]}},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:05.000Z",
             "metrics":{"prompt_tokens":200,"completion_tokens":30,"cached_tokens":8000},
             "message":"done"}
        ]"#,
        ))
        .unwrap();
        assert_eq!(cost.calls.len(), 2);
        assert_eq!(cost.usage_steps, 2);
        // prompt_total = prompt + cached (exclusive semantics detected)
        assert_eq!(cost.calls[0].real_prompt_tokens, Some(8100));
        assert_eq!(cost.calls[1].real_prompt_tokens, Some(8200));
        assert_eq!(cost.calls[0].real_cached_tokens, Some(8000));
        // output = real completion, not estimate
        assert_eq!(cost.calls[0].output_tokens, 50);
        assert_eq!(cost.calls[1].output_tokens, 30);
        // calibrated categories sum exactly to real prompt total
        for c in &cost.calls {
            let sum = c.system_prompt
                + c.skill_definitions
                + c.tool_definitions
                + c.user_messages
                + c.assistant_messages
                + c.tool_results
                + c.injected_context;
            assert_eq!(sum, c.real_prompt_tokens.unwrap() as usize);
        }
        // static floor absorbed the unmeasured system prompt → cacheable fires
        assert!(cost.calls[0].system_prompt > PREFIX_CACHE_MIN);
        assert!(cost.calls[0].cacheable > 0);
        // aggregates
        assert_eq!(cost.total_real_input_tok, 8100 + 8200);
        assert_eq!(cost.total_real_output_tok, 80);
        assert_eq!(cost.total_real_cached_tok, 16000);
    }

    /// OpenAI-style usage: prompt_tokens already includes the cached prefix
    /// (cached <= prompt → no adjustment).
    #[test]
    fn test_usage_calibration_inclusive_semantics() {
        let cost = compute_cost(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "metrics":{"prompt_tokens":5000,"completion_tokens":40,"cached_tokens":4000},
             "message":"ok"}
        ]"#,
        ))
        .unwrap();
        assert_eq!(cost.calls.len(), 1);
        assert_eq!(cost.calls[0].real_prompt_tokens, Some(5000));
        assert_eq!(cost.calls[0].real_completion_tokens, Some(40));
        assert_eq!(cost.calls[0].real_cached_tokens, Some(4000));
        assert_eq!(cost.calls[0].output_tokens, 40);
    }

    /// No usage in the trajectory → pure estimates, zeroed aggregates.
    #[test]
    fn test_usage_absent_fallback() {
        let cost = compute_cost(&traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z","message":"ok"}
        ]"#,
        ))
        .unwrap();
        assert_eq!(cost.usage_steps, 0);
        assert_eq!(cost.total_real_input_tok, 0);
        assert!(cost.calls[0].real_prompt_tokens.is_none());
    }

    /// Prefix caching saves only on the share not already served from cache.
    /// compute_headroom applies exactly that correction (see its test
    /// headroom_discounts_tokens_already_served_from_cache); the candidate
    /// must not advertise the raw cacheable sum on the same cache-warm
    /// trajectory, or the waste table contradicts the headroom card.
    #[test]
    fn fixed_overhead_candidate_discounts_already_cached_tokens() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "metrics":{"prompt_tokens":10100,"completion_tokens":200,"cached_tokens":9500},
             "message":"a"},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:04.000Z",
             "metrics":{"prompt_tokens":10100,"completion_tokens":210,"cached_tokens":9500},
             "message":"b"}
        ]"#,
        );
        let set = extract_waste_candidates(&t).unwrap();
        let c = set
            .candidates
            .iter()
            .find(|c| c.id == "fixed_overhead")
            .expect("fixed_overhead candidate fires on a >2k static region");
        // 9500 of each step's 10100 prompt tokens already come from cache, so
        // only the ~500-600-token uncached remainder per turn is still to
        // gain: the discounted savings stay far below the ~15k the raw
        // prefix-replay sum would report.
        assert!(
            c.potential_save_tokens < 1_500,
            "cache-warm trajectory must not advertise the full prefix replay, got {}",
            c.potential_save_tokens
        );
        assert!(c.potential_save_tokens > 0);
    }

    /// A user message that arrives mid-conversation is replayed only by the
    /// agent turns that FOLLOW it: the turn that completed before the message
    /// was sent never saw it, so it contributes no replay cost. The
    /// prompt-compression candidate must count replays that way.
    #[test]
    fn user_prompt_candidate_counts_only_following_turn_replays() {
        let big = "x ".repeat(4000); // ~2k tokens, over the 1.5k USER_LARGE_MIN
        let t = traj(&format!(
            r#"[
            {{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"{big}"}},
            {{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"a1"}},
            {{"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z","message":"a2"}},
            {{"step_id":4,"source":"agent","timestamp":"2026-07-02T06:30:03.000Z","message":"a3"}},
            {{"step_id":5,"source":"user","timestamp":"2026-07-02T06:30:04.000Z","message":"{big}"}},
            {{"step_id":6,"source":"agent","timestamp":"2026-07-02T06:30:05.000Z","message":"a4"}},
            {{"step_id":7,"source":"agent","timestamp":"2026-07-02T06:30:06.000Z","message":"a5"}},
            {{"step_id":8,"source":"agent","timestamp":"2026-07-02T06:30:07.000Z","message":"a6"}}
        ]"#
        ));
        let set = extract_waste_candidates(&t).unwrap();
        let up = set
            .candidates
            .iter()
            .find(|c| c.id == "user_prompt")
            .expect("user_prompt candidate fires on 2k-token inputs");
        // Leading input: replayed by all 6 turns. Mid-conversation input
        // (after 3 finished turns): replayed by turns 3..5, i.e. 3 turns.
        // 2k tok x 0.6 x (6 + 3) = 10800; counting the finished turn too
        // would report 12000.
        assert_eq!(up.potential_save_tokens, 10_800);
    }

    #[test]
    fn trailing_unreplayed_user_prompt_is_not_emitted_as_waste_candidate() {
        let big = "x ".repeat(4000); // ~2k tokens, over USER_LARGE_MIN
        let t = traj(&format!(
            r#"[
            {{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"hi"}},
            {{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"hello"}},
            {{"step_id":3,"source":"user","timestamp":"2026-07-02T06:30:02.000Z","message":"{big}"}}
        ]"#
        ));
        let set = extract_waste_candidates(&t).unwrap();
        assert!(
            set.candidates.iter().all(|c| c.id != "user_prompt"),
            "trailing unreplayed user prompt must not emit a 0-token candidate: {:?}",
            set.candidates
        );

        let mixed = traj(&format!(
            r#"[
            {{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"{big}"}},
            {{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z","message":"a1"}},
            {{"step_id":3,"source":"user","timestamp":"2026-07-02T06:30:02.000Z","message":"{big}"}}
        ]"#
        ));
        let mixed_set = extract_waste_candidates(&mixed).unwrap();
        let up = mixed_set
            .candidates
            .iter()
            .find(|c| c.id == "user_prompt")
            .expect("earlier replayed user prompt should still emit candidate");
        assert_eq!(up.steps, vec![0]);
        assert!(up.facts.starts_with("1 段超长用户输入"), "{}", up.facts);
    }

    /// `git checkout -b/-B` creates a branch: nothing is discarded, so it is
    /// forward progress, not a reversal. Flagging it BACKTRACK feeds a false
    /// 回退 count into the detour prompt and pads the prevention ceiling
    /// with that turn's tokens.
    #[test]
    fn branch_creation_is_not_a_backtrack() {
        assert!(!is_backtrack_cmd("git checkout -b feature/opt"));
        assert!(!is_backtrack_cmd("git checkout -B feature/opt"));
        assert!(!is_backtrack_cmd("cd /repo && git checkout -b fix/parse"));
        // Discarding and reset forms stay backtracks.
        assert!(is_backtrack_cmd("git checkout -- src/lib.rs"));
        assert!(is_backtrack_cmd("git checkout ."));
        assert!(is_backtrack_cmd("git reset --hard HEAD~1"));
        // `git clean` discards untracked files — a working-tree rewind.
        assert!(is_backtrack_cmd("git clean -fd"));
        assert!(is_backtrack_cmd("git clean -n"));

        // End to end: the ledger and the detour facts must not count a
        // branch creation as a backtrack.
        let mut steps = String::from(
            r#"{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"start"}"#,
        );
        steps.push_str(
            r#",{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
                "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"git checkout -b feature/opt"}}],
                "observation":{"results":[{"source_call_id":"c1","content":"Switched to a new branch"}]}}"#,
        );
        for id in 3..=6 {
            steps.push_str(&format!(
                r#",{{"step_id":{id},"source":"agent","timestamp":"2026-07-02T06:30:0{id}.000Z","message":"working"}}"#
            ));
        }
        let t = traj(&format!("[{steps}]"));
        let set = extract_waste_candidates(&t).unwrap();
        let detour = set
            .candidates
            .iter()
            .find(|c| c.id == "detour")
            .expect("detour fires on a 5-turn trajectory");
        assert!(
            detour.facts.contains("0 处回退"),
            "branch creation must not count as a backtrack: {}",
            detour.facts
        );
        assert!(
            set.ledger.iter().all(|r| !r.backtrack),
            "no ledger row may carry the BACKTRACK flag: {:?}",
            set.ledger
        );
    }

    /// Inspecting the stash (`git stash list` / `git stash show`) discards
    /// nothing, exactly like creating a branch: the command reads what is
    /// stashed instead of rewinding the working tree. The bare-substring match
    /// still flagged it, so a turn that only looked at the stash counted as a
    /// reversal in the ledger, the detour facts and the prevention ceiling.
    #[test]
    fn stash_inspection_is_not_a_backtrack() {
        assert!(!is_backtrack_cmd("git stash list"));
        assert!(!is_backtrack_cmd("git stash show -p stash@{0}"));
        assert!(!is_backtrack_cmd("cd /repo && git stash list"));
        assert!(!is_backtrack_cmd("git stash show --stat"));

        // Stash forms that do change the working tree stay backtracks.
        assert!(is_backtrack_cmd("git stash"));
        assert!(is_backtrack_cmd("git stash pop"));
        assert!(is_backtrack_cmd("git stash drop"));
        assert!(is_backtrack_cmd("git stash push -m wip"));

        // End to end: the ledger and the detour facts must not count a stash
        // listing as a backtrack.
        let mut steps = String::from(
            r#"{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"start"}"#,
        );
        steps.push_str(
            r#",{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
                "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"git stash list"}}],
                "observation":{"results":[{"source_call_id":"c1","content":"stash@{0}: WIP on main"}]}}"#,
        );
        for id in 3..=6 {
            steps.push_str(&format!(
                r#",{{"step_id":{id},"source":"agent","timestamp":"2026-07-02T06:30:0{id}.000Z","message":"working"}}"#
            ));
        }
        let t = traj(&format!("[{steps}]"));
        let set = extract_waste_candidates(&t).unwrap();
        let detour = set
            .candidates
            .iter()
            .find(|c| c.id == "detour")
            .expect("detour fires on a 5-turn trajectory");
        assert!(
            detour.facts.contains("0 处回退"),
            "a stash listing must not count as a backtrack: {}",
            detour.facts
        );
        assert!(
            set.ledger.iter().all(|r| !r.backtrack),
            "no ledger row may carry the BACKTRACK flag: {:?}",
            set.ledger
        );
    }

    /// The keyword table is matched against the *command* a call ran, not
    /// against its argument blob. `command_summary` serializes the whole
    /// `arguments` object, so arguments that merely *mention* a reversal — a
    /// `Grep` for the pattern `git stash pop`, an `Edit` whose replacement text
    /// quotes 回退 — used to flag the turn BACKTRACK and inflate the detour
    /// facts' 回退 count, while a real reversal truncated past the summary
    /// window was missed.
    #[test]
    fn arguments_mentioning_a_reversal_are_not_a_backtrack() {
        let build = |name: &str, arguments: &str| {
            let mut steps = String::from(
                r#"{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"start"}"#,
            );
            steps.push_str(&format!(
                r#",{{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
                    "tool_calls":[{{"tool_call_id":"c1","function_name":"{name}","arguments":{arguments}}}],
                    "observation":{{"results":[{{"source_call_id":"c1","content":"done"}}]}}}}"#
            ));
            for id in 3..=6 {
                steps.push_str(&format!(
                    r#",{{"step_id":{id},"source":"agent","timestamp":"2026-07-02T06:30:0{id}.000Z","message":"working"}}"#
                ));
            }
            extract_waste_candidates(&traj(&format!("[{steps}]"))).unwrap()
        };
        let backtracks = |set: &crate::cost::WasteCandidateSet| {
            (
                set.ledger.iter().filter(|row| row.backtrack).count(),
                set.candidates
                    .iter()
                    .find(|candidate| candidate.id == "detour")
                    .map(|candidate| candidate.facts.contains("1 处回退"))
                    .unwrap_or(false),
            )
        };

        // Calls whose *arguments* name a reversal but which ran no command at
        // all: a search pattern, an edit body, a document path.
        for (name, arguments) in [
            ("Grep", r#"{"pattern":"git stash pop","path":"src"}"#),
            ("Grep", r#"{"pattern":"git reset --hard","glob":"*.md"}"#),
            (
                "Edit",
                r#"{"file_path":"src/a.rs","new_string":"// 回退到旧实现"}"#,
            ),
            (
                "Write",
                r#"{"file_path":"docs/plan.md","content":"撤销上一次改动"}"#,
            ),
            ("Read", r#"{"file_path":"docs/git-revert.md"}"#),
        ] {
            let (rows, facts_say_one) = backtracks(&build(name, arguments));
            assert_eq!(rows, 0, "{name} {arguments} must not flag a ledger row");
            assert!(!facts_say_one, "{name} {arguments} must not count a 回退");
        }

        // A real reversal still is one.
        let (rows, facts_say_one) =
            backtracks(&build("Bash", r#"{"command":"git reset --hard HEAD~1"}"#));
        assert_eq!(rows, 1, "a real reversal must still flag its ledger row");
        assert!(facts_say_one, "a real reversal must still be counted");
    }

    /// `git switch` is git 2.23's spelling of `git checkout <branch>`, so the
    /// same branch move must count the same way. Before this the modern
    /// spelling was invisible to the heuristic: an agent abandoning a line of
    /// work via `git switch` fed a false 0 回退 count into the detour prompt
    /// and kept its tokens out of the prevention ceiling, while the legacy
    /// `git checkout <branch>` counted.
    #[test]
    fn branch_moves_by_the_modern_spelling_are_backtracks() {
        assert!(is_backtrack_cmd("git switch main"));
        assert!(is_backtrack_cmd("cd /repo && git switch feature/opt"));
        // Branch creation by its modern spelling discards nothing, exactly
        // like `git checkout -b`.
        assert!(!is_backtrack_cmd("git switch -c fix/parse"));
        assert!(!is_backtrack_cmd("git switch -C fix/parse"));
        assert!(!is_backtrack_cmd("git switch --create fix/parse"));
        // The legacy spellings keep their #5532 behavior.
        assert!(is_backtrack_cmd("git checkout main"));
        assert!(!is_backtrack_cmd("git checkout -b feature/opt"));

        // End to end: a branch move by its modern spelling must mark the
        // ledger row BACKTRACK and count in the detour facts.
        let mut steps = String::from(
            r#"{"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"start"}"#,
        );
        steps.push_str(
            r#",{"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:01.000Z",
                "tool_calls":[{"tool_call_id":"c1","function_name":"Bash","arguments":{"command":"git switch main"}}],
                "observation":{"results":[{"source_call_id":"c1","content":"Switched to branch 'main'"}]}}"#,
        );
        for id in 3..=6 {
            steps.push_str(&format!(
                r#",{{"step_id":{id},"source":"agent","timestamp":"2026-07-02T06:30:0{id}.000Z","message":"working"}}"#
            ));
        }
        let t = traj(&format!("[{steps}]"));
        let set = extract_waste_candidates(&t).unwrap();
        let detour = set
            .candidates
            .iter()
            .find(|c| c.id == "detour")
            .expect("detour fires on a 5-turn trajectory");
        assert!(
            detour.facts.contains("1 处回退"),
            "a branch move by its modern spelling must count as a backtrack: {}",
            detour.facts
        );
        assert!(
            set.ledger.iter().any(|r| r.backtrack),
            "the branch-move row must carry the BACKTRACK flag: {:?}",
            set.ledger
        );
    }

    #[test]
    fn final_metrics_normalize_exclusive_cached_prompt_tokens() {
        let mut with_steps = traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "metrics":{"prompt_tokens":100,"completion_tokens":50,"cached_tokens":8000},
             "message":"a"},
            {"step_id":3,"source":"agent","timestamp":"2026-07-02T06:30:04.000Z",
             "metrics":{"prompt_tokens":200,"completion_tokens":30,"cached_tokens":8000},
             "message":"b"}
        ]"#,
        );
        with_steps.final_metrics = Some(crate::atif::AtifFinalMetrics {
            total_prompt_tokens: Some(300),
            total_completion_tokens: Some(80),
            total_cached_tokens: Some(16_000),
            total_steps: None,
            extra: None,
        });

        let cost = compute_cost(&with_steps).expect("compute_cost");
        assert_eq!(cost.total_real_input_tok, 16_300);
        assert_eq!(cost.total_real_cached_tok, 16_000);
        let metrics = compute_ratio_metrics(&cost);
        let m3 = metrics.m3_cache_hit_rate.expect("m3");
        assert!(m3 <= 1.0, "m3_cache_hit_rate must stay in [0, 1], got {m3}");

        let mut empty_steps = traj("[]");
        empty_steps.final_metrics = with_steps.final_metrics.clone();
        let empty_cost = compute_cost(&empty_steps).expect("empty compute_cost");
        assert_eq!(empty_cost.total_real_input_tok, 16_300);
        assert_eq!(empty_cost.total_real_cached_tok, 16_000);
    }

    #[test]
    fn final_prompt_without_final_cached_uses_step_cached_hint_to_preserve_input_ge_cached() {
        let mut t = traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"go"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "metrics":{"prompt_tokens":100,"completion_tokens":50,"cached_tokens":8000},
             "message":"a"}
        ]"#,
        );
        // final_metrics omits total_cached_tokens; total_prompt_tokens (100) < step cached sum (8000).
        t.final_metrics = Some(crate::atif::AtifFinalMetrics {
            total_prompt_tokens: Some(100),
            total_completion_tokens: Some(50),
            total_cached_tokens: None,
            total_steps: None,
            extra: None,
        });

        let cost = compute_cost(&t).expect("compute_cost");
        assert_eq!(cost.total_real_cached_tok, 8_000);
        assert_eq!(cost.total_real_input_tok, 8_100);
        let m3 = compute_ratio_metrics(&cost).m3_cache_hit_rate.expect("m3");
        assert!(m3 <= 1.0, "m3_cache_hit_rate must stay in [0, 1], got {m3}");
    }

    #[test]
    fn turn_ledger_records_multi_file_apply_patch_targets() {
        let t = traj(
            r#"[
            {"step_id":1,"source":"user","timestamp":"2026-07-02T06:30:00.000Z","message":"patch"},
            {"step_id":2,"source":"agent","timestamp":"2026-07-02T06:30:02.000Z",
             "metrics":{"prompt_tokens":100,"completion_tokens":50},
             "tool_calls":[
               {"tool_call_id":"c1","function_name":"apply_patch","arguments":{"raw":"*** Begin Patch\n*** Update File: src/a.rs\n*** Move to: src/b.rs\n@@\n*** Add File: src/c.rs\n+fn c() {}\n*** Delete File: src/d.rs\n*** End Patch"}}
             ],
             "observation":{"results":[{"source_call_id":"c1","content":"ok"}]}}
        ]"#,
        );
        let cost = compute_cost(&t).expect("compute_cost");
        let ledger = build_turn_ledger(&cost, &t);
        assert_eq!(ledger.len(), 1);
        assert_eq!(
            ledger[0].files,
            vec![
                "src/b.rs".to_string(),
                "src/c.rs".to_string(),
                "src/d.rs".to_string(),
            ]
        );
    }
}
