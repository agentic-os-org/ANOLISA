//! Episodic memory extraction — identifies tool-call chains that form
//! coherent task episodes from session audit logs.
//!
//! An "episode" is a sequence of tool calls that together describe:
//! "what the agent tried → what happened → what was the outcome".

use std::collections::HashSet;

use serde::{Deserialize, Serialize};

use super::fact::{ConsolidatedFact, FactCategory, code_span_verbatim, span_safe};
use super::heuristics::OwnedAuditEntry;

/// A single step within an episode.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EpisodeStep {
    pub step: usize,
    pub tool: String,
    /// Brief description of the input (query, path, etc.).
    pub input: String,
    /// Brief description of the result.
    pub result: String,
}

/// Outcome of an episode.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub enum EpisodeOutcome {
    Success,
    Partial,
    Failed,
    Promoted,
    Recovered,
}

impl std::fmt::Display for EpisodeOutcome {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            EpisodeOutcome::Success => write!(f, "success"),
            EpisodeOutcome::Partial => write!(f, "partial"),
            EpisodeOutcome::Failed => write!(f, "failed"),
            EpisodeOutcome::Promoted => write!(f, "promoted"),
            EpisodeOutcome::Recovered => write!(f, "recovered"),
        }
    }
}

/// A complete episode — a coherent task sequence from the session log.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Episode {
    pub id: String,
    pub session_id: String,
    /// What triggered this episode (first tool call description).
    pub trigger: String,
    pub chain: Vec<EpisodeStep>,
    pub outcome: EpisodeOutcome,
    /// Duration in seconds from first to last step.
    pub duration_secs: u64,
    pub error_count: usize,
    pub created_at: String,
}

impl Episode {
    pub fn new(
        session_id: &str,
        trigger: String,
        chain: Vec<EpisodeStep>,
        outcome: EpisodeOutcome,
        error_count: usize,
        duration_secs: u64,
    ) -> Self {
        let id = ulid::Ulid::new().to_string();
        let now = chrono::Utc::now().to_rfc3339();

        Self {
            id,
            session_id: session_id.to_string(),
            trigger,
            chain,
            outcome,
            duration_secs,
            error_count,
            created_at: now,
        }
    }

    /// Serialize as markdown with YAML frontmatter.
    pub fn to_markdown(&self) -> String {
        let mut out = String::from("---\n");
        out.push_str(&format!("id: {}\n", self.id));
        out.push_str(&format!("session_id: {}\n", self.session_id));
        out.push_str(&format!("trigger: {}\n", self.sanitize(&self.trigger)));
        out.push_str(&format!("outcome: {}\n", self.outcome));
        out.push_str(&format!("error_count: {}\n", self.error_count));
        out.push_str(&format!("duration_secs: {}\n", self.duration_secs));
        out.push_str(&format!("created_at: {}\n", self.created_at));
        out.push_str("---\n\n");

        for step in &self.chain {
            out.push_str(&format!("## Step {}: {}\n", step.step, step.tool));
            if !step.input.is_empty() {
                out.push_str(&format!("- Input: {}\n", code_span_verbatim(&step.input)));
            }
            if !step.result.is_empty() {
                out.push_str(&format!("- Result: {}\n", step.result));
            }
            out.push('\n');
        }

        out
    }

    /// Serialize as a single JSONL line.
    pub fn to_jsonl(&self) -> std::result::Result<String, serde_json::Error> {
        serde_json::to_string(self)
    }

    /// Convert to a ConsolidatedFact for integration with consolidation.
    pub fn to_fact(&self) -> ConsolidatedFact {
        // Interpolated values are path-or-error text of arbitrary shape.
        // Paths (chain inputs, the trigger) are quoted through
        // code_span_verbatim so the date normalizer copies them
        // verbatim; code_span would swap a backtick for an apostrophe
        // and rename the file in the body. The bare step results stay
        // prose: sanitization plus the normalizer's path-context guard
        // protect them.
        let chain_summary = self
            .chain
            .iter()
            .map(|s| format!("{}: {}", s.tool, code_span_verbatim(&s.input)))
            .collect::<Vec<_>>()
            .join(" → ");

        let content = format!(
            "Episode ({} steps, {}): {}\n\n{}\n\nChain: {}",
            self.chain.len(),
            self.outcome,
            code_span_verbatim(&self.trigger),
            self.chain
                .iter()
                .map(|s| format!("Step {}: {} → {}", s.step, s.tool, span_safe(&s.result)))
                .collect::<Vec<_>>()
                .join("\n"),
            chain_summary,
        );

        ConsolidatedFact::new(
            &self.session_id,
            FactCategory::Episodic,
            format!("情景: {}", self.trigger),
            content,
            "episodic".into(),
            self.chain
                .iter()
                .filter_map(|s| {
                    if s.input.starts_with('/') || s.input.contains('/') {
                        Some(s.input.clone())
                    } else {
                        None
                    }
                })
                .collect(),
            match self.outcome {
                EpisodeOutcome::Success | EpisodeOutcome::Promoted | EpisodeOutcome::Recovered => {
                    0.9
                }
                EpisodeOutcome::Partial => 0.7,
                EpisodeOutcome::Failed => 0.5,
            },
        )
    }

    /// Sanitize a value for safe frontmatter inclusion.
    /// Replaces newlines and ASCII control chars with spaces.
    /// Does NOT apply YAML double-quoting or backslash escaping:
    /// the hand-rolled frontmatter readers do not interpret those.
    fn sanitize(&self, s: &str) -> String {
        s.chars()
            .map(|c| match c {
                '\n' | '\r' => ' ',
                c if c.is_ascii_control() => ' ',
                other => other,
            })
            .collect()
    }
}

/// An episode together with the audit entries it actually retained. The
/// patterns deliberately overlap, so the retained entries are what makes
/// "these two episodes describe the same memory" decidable; they are an
/// extraction detail and are not part of the serialized [`Episode`].
///
/// This is deliberately *not* the inclusive `first..=last` range the episode
/// spans. `extract_promote_chain` retains the source read, the scratch write
/// and the promote — three calls out of a range that can wrap any number of
/// unrelated tasks in between — so the range claims material the episode does
/// not carry, and comparing ranges discards that material as a duplicate.
#[derive(Debug)]
struct SpannedEpisode {
    episode: Episode,
    /// Indices of the audit entries the episode retained, in ascending order.
    indices: Vec<usize>,
}

impl SpannedEpisode {
    fn new(episode: Episode, indices: Vec<usize>) -> Self {
        Self { episode, indices }
    }
}

/// Extract episodes from a sequence of audit entries.
/// Returns up to `max_episodes` episodes.
/// `session_id` is the actual session identifier, propagated to every
/// episode so that facts derived from them carry the correct ownership.
pub fn extract_episodes(
    entries: &[OwnedAuditEntry],
    session_id: &str,
    min_steps: usize,
    max_episodes: usize,
) -> Vec<Episode> {
    if max_episodes == 0 {
        return Vec::new();
    }

    let mut episodes = Vec::new();

    // Each pattern emits distinct sets of calls. Its (limit + 1)th ranked
    // match already has at least `limit` distinct matches ahead of it, even
    // when some also match another pattern. Fixed-length patterns can stop
    // in scan order. General chains must rank by length first.

    // Pattern 1: search → read → edit → read (edit-verify cycle)
    episodes.extend(extract_edit_cycle(entries, session_id, max_episodes));

    // Pattern 2: read → write(scratch) → promote
    episodes.extend(extract_promote_chain(entries, session_id, max_episodes));

    // Pattern 3: error → retry → success
    episodes.extend(extract_error_recovery(entries, session_id, max_episodes));

    // Pattern 4: general task chains (≥min_steps consecutive diverse calls)
    episodes.extend(extract_general_chains(
        entries,
        session_id,
        min_steps,
        max_episodes,
    ));

    if episodes.len() <= 1 {
        return episodes.into_iter().map(|s| s.episode).collect();
    }

    // Stable sorting keeps specific patterns ahead of equally long task chains.
    episodes.sort_by_key(|e| std::cmp::Reverse(e.episode.chain.len()));

    // Only identical call indices describe the same episode. A recovery inside
    // a longer chain still carries its own outcome. Keep the first match in
    // ranked order and stop once distinct episodes have filled the budget.
    let mut seen = HashSet::new();
    episodes
        .into_iter()
        .filter_map(|span| seen.insert(span.indices).then_some(span.episode))
        .take(max_episodes)
        .collect()
}

// ── Pattern 1: Edit-Verify Cycle ──────────────────────────────────
// search/grep → read → edit → read

fn extract_edit_cycle(
    entries: &[OwnedAuditEntry],
    session_id: &str,
    limit: usize,
) -> Vec<SpannedEpisode> {
    let mut episodes = Vec::new();
    let mut i = 0;

    while episodes.len() < limit && i + 3 < entries.len() {
        // Look for search/grep
        let is_search = entries[i].tool == "memory_search" || entries[i].tool == "mem_grep";
        if !is_search {
            i += 1;
            continue;
        }

        // Check subsequent: read → edit → read
        let j = i + 1;
        if j >= entries.len() || !is_read(&entries[j]) {
            i += 1;
            continue;
        }

        let k = j + 1;
        if k >= entries.len() || entries[k].tool != "mem_edit" {
            i += 1;
            continue;
        }

        let l = k + 1;
        if l >= entries.len() || !is_read(&entries[l]) {
            i += 1;
            continue;
        }

        // Found a full cycle: search → read → edit → read
        let chain = vec![
            make_step(1, &entries[i]),
            make_step(2, &entries[j]),
            make_step(3, &entries[k]),
            make_step(4, &entries[l]),
        ];

        let error_count = entries[i..=l].iter().filter(|e| !e.ok).count();
        let outcome = if error_count == 0 {
            EpisodeOutcome::Success
        } else {
            EpisodeOutcome::Partial
        };

        let trigger = format!("{} {}", entries[i].tool, entries[i].path);
        let duration = duration_between(&entries[i].ts, &entries[l].ts);

        episodes.push(SpannedEpisode::new(
            Episode::new(session_id, trigger, chain, outcome, error_count, duration),
            vec![i, j, k, l],
        ));

        i = l + 1; // Skip past this episode
    }

    episodes
}

// ── Pattern 2: Promote Chain ──────────────────────────────────────
// read → write(scratch/) → promote

fn extract_promote_chain(
    entries: &[OwnedAuditEntry],
    session_id: &str,
    limit: usize,
) -> Vec<SpannedEpisode> {
    let mut episodes = Vec::new();
    let mut last_read = None;
    let mut scratch_pair = None;

    for (i, entry) in entries.iter().enumerate() {
        if episodes.len() == limit {
            break;
        }
        if is_read(entry) {
            last_read = Some(i);
        } else if entry.tool == "mem_write" && entry.path.starts_with("scratch/") {
            // A later read cannot change the source of this write. Multiple
            // promotions may refer to the same pair until the next write.
            scratch_pair = last_read.map(|read| (read, i));
        } else if entry.tool == "mem_promote" {
            let Some((ri, wi)) = scratch_pair else {
                continue;
            };
            let chain = vec![
                make_step(1, &entries[ri]),
                make_step(2, &entries[wi]),
                make_step(3, &entries[i]),
            ];

            let trigger = format!("promote: {}", entries[i].path);
            let duration = duration_between(&entries[ri].ts, &entries[i].ts);
            episodes.push(SpannedEpisode::new(
                Episode::new(
                    session_id,
                    trigger,
                    chain,
                    EpisodeOutcome::Promoted,
                    0,
                    duration,
                ),
                // Only these three calls are retained; everything between
                // `ri` and `i` belongs to whatever else the session did.
                vec![ri, wi, i],
            ));
        }
    }

    episodes
}

// ── Pattern 3: Error Recovery ─────────────────────────────────────
// tool(error) → tool(ok) or different_tool(ok)

fn extract_error_recovery(
    entries: &[OwnedAuditEntry],
    session_id: &str,
    limit: usize,
) -> Vec<SpannedEpisode> {
    let mut episodes = Vec::new();

    for i in 0..entries.len().saturating_sub(1) {
        if episodes.len() == limit {
            break;
        }
        if entries[i].ok || entries[i].error.is_none() {
            continue;
        }

        // Look for a successful follow-up within next 3 entries. Only a
        // same-tool retry (and matching non-empty path for path-scoped file
        // operations) counts as genuinely recovered; keep scanning past an
        // unrelated success so a later matching retry is still recognized,
        // and fall back to Partial / 0.7 if only an unrelated step succeeded.
        let mut first_partial: Option<usize> = None;
        let mut matched: Option<usize> = None;
        for j in (i + 1)..(i + 4).min(entries.len()) {
            if !entries[j].ok {
                continue;
            }
            if is_matching_recovery(&entries[i], &entries[j]) {
                matched = Some(j);
                break;
            }
            first_partial.get_or_insert(j);
        }
        if let Some((j, outcome)) = matched
            .map(|j| (j, EpisodeOutcome::Recovered))
            .or_else(|| first_partial.map(|j| (j, EpisodeOutcome::Partial)))
        {
            let chain = vec![make_step(1, &entries[i]), make_step(2, &entries[j])];
            let trigger = format!("error recovery: {}", entries[i].tool);
            let duration = duration_between(&entries[i].ts, &entries[j].ts);
            episodes.push(SpannedEpisode::new(
                Episode::new(session_id, trigger, chain, outcome, 1, duration),
                vec![i, j],
            ));
        }
    }

    episodes
}

/// Whether `succeeded` genuinely retries the same failed operation. Path- and
/// query-scoped tools require a matching non-empty target (and unsanitized
/// query text for search tools, since length markers collide across queries).
/// `mem_grep` logs only the directory without its pattern, so it cannot verify
/// query identity and is treated as partial. `mem_diff` logs both operands
/// unambiguously via `audit::diff_audit_path` on both failure and success, so
/// exact equality identifies a retry of the same pair.
fn is_matching_recovery(failed: &OwnedAuditEntry, succeeded: &OwnedAuditEntry) -> bool {
    if succeeded.tool != failed.tool {
        return false;
    }
    if failed.tool == "mem_grep" {
        return false;
    }
    let query_scoped = matches!(failed.tool.as_str(), "mem_search" | "memory_search");
    let path_scoped = query_scoped
        || matches!(
            failed.tool.as_str(),
            "mem_edit"
                | "mem_write"
                | "mem_append"
                | "mem_delete"
                | "mem_remove"
                | "mem_promote"
                | "mem_mkdir"
                | "mem_revert"
                | "mem_read"
                | "mem_diff"
                | "mem_list"
                | "mem_snapshot_restore"
        );
    if !path_scoped {
        return true;
    }
    if failed.path.is_empty() || succeeded.path != failed.path {
        return false;
    }
    !(query_scoped && crate::audit::is_sanitized_query_path(&failed.path))
}

// ── Pattern 4: General Task Chains ────────────────────────────────
// ≥min_steps consecutive diverse tool calls

fn extract_general_chains(
    entries: &[OwnedAuditEntry],
    session_id: &str,
    min_steps: usize,
    limit: usize,
) -> Vec<SpannedEpisode> {
    // Keep only offsets until we know which chains can fit the budget.
    let mut ranges = Vec::new();
    let mut start = 0;
    let mut last_read = None;
    for (i, entry) in entries.iter().enumerate() {
        let repeated_read = is_read(entry) && last_read == Some(entry.path.as_str());
        if entry.tool == "mem_list" || repeated_read {
            if i > start && i - start >= min_steps {
                ranges.push(start..i);
            }
            start = i + 1;
            // Noise does not change the last non-noise tool.
            continue;
        }
        last_read = is_read(entry).then_some(entry.path.as_str());
    }
    if start < entries.len() && entries.len() - start >= min_steps {
        ranges.push(start..entries.len());
    }

    if ranges.len() > limit {
        ranges.sort_by_key(|range| std::cmp::Reverse(range.len()));
        ranges.truncate(limit);
    }

    ranges
        .into_iter()
        .map(|range| {
            let calls = &entries[range.clone()];
            let chain = calls
                .iter()
                .enumerate()
                .map(|(step, entry)| make_step(step + 1, entry))
                .collect();
            let error_count = calls.iter().filter(|entry| !entry.ok).count();
            let outcome = if error_count == 0 {
                EpisodeOutcome::Success
            } else {
                EpisodeOutcome::Partial
            };
            let trigger = format!("task chain: {} tools", range.len());
            let duration = duration_between(&entries[range.start].ts, &entries[range.end - 1].ts);
            SpannedEpisode::new(
                Episode::new(session_id, trigger, chain, outcome, error_count, duration),
                range.collect(),
            )
        })
        .collect()
}

fn is_read(e: &OwnedAuditEntry) -> bool {
    e.tool == "mem_read"
}

/// Calculate the duration in seconds between two RFC3339 timestamp strings.
/// Returns 0 on parse failure (best-effort).
fn duration_between(before: &str, after: &str) -> u64 {
    if let (Ok(a), Ok(b)) = (
        chrono::DateTime::parse_from_rfc3339(before),
        chrono::DateTime::parse_from_rfc3339(after),
    ) {
        b.signed_duration_since(a).num_seconds().max(0) as u64
    } else {
        0
    }
}

fn make_step(step: usize, entry: &OwnedAuditEntry) -> EpisodeStep {
    let input = if !entry.path.is_empty() {
        entry.path.clone()
    } else {
        String::new()
    };

    let result = if entry.ok {
        if let Some(bytes) = entry.bytes {
            format!("{} bytes", bytes)
        } else {
            "ok".to_string()
        }
    } else {
        entry.error.clone().unwrap_or_else(|| "failed".to_string())
    };

    EpisodeStep {
        step,
        tool: entry.tool.clone(),
        input,
        result,
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::consolidation::quality::normalize_relative_dates;
    use chrono::Utc;

    fn make_entry(
        tool: &str,
        path: &str,
        ok: bool,
        error: Option<&str>,
        bytes: Option<u64>,
    ) -> OwnedAuditEntry {
        OwnedAuditEntry {
            ts: Utc::now().to_rfc3339(),
            tool: tool.to_string(),
            path: path.to_string(),
            ok,
            bytes,
            error: error.map(String::from),
            trace_id: None,
        }
    }

    /// The 8-call sequence from the PR #8305 review: a promote chain that
    /// retains calls `0, 1, 7` while spanning `0..=7`, so the independent
    /// task at `3, 4, 5` sits inside the span without sharing a single call
    /// with the episode that claims it.
    fn promote_span_entries() -> Vec<OwnedAuditEntry> {
        vec![
            make_entry("mem_read", "source/context.md", true, None, Some(120)),
            make_entry("mem_write", "scratch/draft.md", true, None, Some(150)),
            // mem_list is chain noise: it separates the two spans below.
            make_entry("mem_list", "notes/", true, None, Some(2)),
            make_entry("mem_write", "notes/independent.md", true, None, Some(40)),
            make_entry("mem_append", "notes/independent.md", true, None, Some(10)),
            make_entry("mem_read", "notes/other.md", true, None, Some(80)),
            make_entry("mem_list", "notes/", true, None, Some(2)),
            make_entry(
                "mem_promote",
                "scratch/draft.md -> saved/draft.md",
                true,
                None,
                Some(150),
            ),
        ]
    }

    #[test]
    fn detects_edit_verify_cycle() {
        let entries = vec![
            make_entry("memory_search", "bm25:rust config", true, None, Some(3)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
            make_entry("mem_edit", "src/config.rs", true, None, Some(1)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
        ];
        let episodes = extract_edit_cycle(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        assert_eq!(episodes[0].episode.chain.len(), 4);
        assert_eq!(episodes[0].episode.outcome, EpisodeOutcome::Success);
        assert_eq!(
            episodes[0].indices,
            vec![0, 1, 2, 3],
            "the episode must retain exactly the cycle's four entries"
        );
    }

    #[test]
    fn edit_verify_cycle_with_any_failed_step_is_partial() {
        for failed_step in 0..4 {
            let mut entries = vec![
                make_entry("mem_grep", "config", true, None, Some(1)),
                make_entry("mem_read", "notes/config.md", true, None, Some(200)),
                make_entry("mem_edit", "notes/config.md", true, None, Some(1)),
                make_entry("mem_read", "notes/config.md", true, None, Some(200)),
            ];
            entries[failed_step].ok = false;
            entries[failed_step].error = Some("operation failed".into());
            let episodes = extract_edit_cycle(&entries, "test-sid", usize::MAX);
            assert_eq!(episodes.len(), 1);
            assert_eq!(
                episodes[0].episode.outcome,
                EpisodeOutcome::Partial,
                "step {failed_step}"
            );
            assert_eq!(episodes[0].episode.error_count, 1);
            assert_eq!(episodes[0].episode.to_fact().confidence, 0.7);
        }
    }

    #[test]
    fn episodic_fact_paths_survive_normalization_verbatim() {
        // #7810 for the episodic rule, through the real extractors: the
        // promote-chain trigger embeds the raw store path in prose and
        // the edit-cycle trigger embeds the raw search query, so both
        // are exactly the shapes the normalizer rewrites when
        // unprotected.
        let promote_entries = vec![
            make_entry("mem_read", "notes/today/a.md", true, None, Some(200)),
            make_entry("mem_write", "scratch/draft.md", true, None, Some(10)),
            make_entry("mem_promote", "notes/today/a.md", true, None, Some(10)),
        ];
        let episodes = extract_promote_chain(&promote_entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        let fact = episodes[0].episode.to_fact();
        let normalized = normalize_relative_dates(&fact.content);
        // Occurrence conservation: every narrated path must appear
        // exactly as often after normalization as before — one rewritten
        // occurrence would break the count and leave the body
        // disagreeing with the related_paths frontmatter.
        for path in &fact.related_paths {
            assert_eq!(
                fact.content.matches(path.as_str()).count(),
                normalized.matches(path.as_str()).count(),
                "body/related_paths disagree for {path:?}\n{normalized}"
            );
        }

        let edit_entries = vec![
            make_entry(
                "memory_search",
                "bm25:today standup notes",
                true,
                None,
                Some(3),
            ),
            make_entry("mem_read", "notes/today/standup.md", true, None, Some(200)),
            make_entry("mem_edit", "notes/today/standup.md", true, None, Some(1)),
            make_entry("mem_read", "notes/today/standup.md", true, None, Some(200)),
        ];
        let episodes = extract_edit_cycle(&edit_entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        let fact = episodes[0].episode.to_fact();
        let normalized = normalize_relative_dates(&fact.content);
        // The trigger quotes the raw query through code_span_verbatim,
        // so the query — date keyword included — survives verbatim.
        assert!(
            normalized.contains("bm25:today standup notes"),
            "{normalized}"
        );
        for path in &fact.related_paths {
            assert_eq!(
                fact.content.matches(path.as_str()).count(),
                normalized.matches(path.as_str()).count(),
                "body/related_paths disagree for {path:?}\n{normalized}"
            );
        }
    }

    #[test]
    fn episodic_chain_with_a_pathless_step_keeps_paths_verbatim() {
        // A tool call whose audit entry carries no path
        // (memory_get_context logs path: "") interpolates an empty
        // value into the chain summary. Unpadded, its two delimiters
        // fuse into an isolated run; the pairing then closes on the
        // next value's opening delimiter, so the backtick-carrying
        // path after it is left outside any span and its date keyword
        // gets rewritten — the #7810 corruption through the back door.
        // Occurrence conservation must hold for every narrated path,
        // including the one past the pathless step.
        let entries = vec![
            make_entry("mem_write", "notes/a.md", true, None, Some(10)),
            make_entry("memory_get_context", "", true, None, Some(500)),
            make_entry("mem_read", "notes/my-today`x.md", true, None, Some(100)),
            make_entry("mem_edit", "notes/a.md", true, None, Some(5)),
        ];
        let episodes = extract_general_chains(&entries, "test-sid", 3, usize::MAX);
        assert_eq!(episodes.len(), 1);
        let fact = episodes[0].episode.to_fact();
        let normalized = normalize_relative_dates(&fact.content);
        for path in &fact.related_paths {
            assert_eq!(
                fact.content.matches(path.as_str()).count(),
                normalized.matches(path.as_str()).count(),
                "body/related_paths disagree for {path:?}\n{normalized}"
            );
        }
    }

    #[test]
    fn episodic_error_text_sanitizes_backticks_and_still_normalizes() {
        // Repro B: the step result is the raw Display output of a failed
        // tool call; a stray backtick must be sanitized (not disable
        // normalization for the rest of the fact) and prose dates after
        // it must still rewrite.
        let entries = vec![
            make_entry(
                "mem_edit",
                "notes/today/a.md",
                false,
                Some("missing `config.toml entry, deployed yesterday"),
                None,
            ),
            make_entry("mem_read", "notes/today/a.md", true, None, Some(100)),
        ];
        let episodes = extract_error_recovery(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        let fact = episodes[0].episode.to_fact();
        let normalized = normalize_relative_dates(&fact.content);
        assert!(!normalized.contains("`config"), "{normalized}");
        assert!(normalized.contains("'config.toml entry"), "{normalized}");
        assert!(!normalized.contains("yesterday"), "{normalized}");
        for path in &fact.related_paths {
            assert_eq!(
                fact.content.matches(path.as_str()).count(),
                normalized.matches(path.as_str()).count(),
                "body/related_paths disagree for {path:?}\n{normalized}"
            );
        }
    }

    #[test]
    fn detects_promote_chain() {
        let entries = vec![
            make_entry("mem_read", "notes/template.md", true, None, Some(100)),
            make_entry("mem_write", "scratch/new.md", true, None, Some(150)),
            make_entry(
                "mem_promote",
                "scratch/new.md -> notes/new.md",
                true,
                None,
                Some(150),
            ),
        ];
        let episodes = extract_promote_chain(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        assert_eq!(episodes[0].episode.chain.len(), 3);
        assert_eq!(episodes[0].episode.outcome, EpisodeOutcome::Promoted);
        assert_eq!(
            episodes[0].indices,
            vec![0, 1, 2],
            "the episode retains the source read, the scratch write and the promote"
        );
    }

    #[test]
    fn failed_edit_followed_by_read_is_partial_not_recovered() {
        let entries = vec![
            make_entry("mem_write", "notes/ev.md", true, None, Some(22)),
            make_entry(
                "mem_edit",
                "notes/ev.md",
                false,
                Some("invalid argument: old_str not found in 'notes/ev.md'"),
                None,
            ),
            make_entry("mem_read", "notes/ev.md", true, None, Some(22)),
        ];
        let episodes = extract_episodes(&entries, "test-sid", 3, 10);
        let recovery = episodes
            .iter()
            .find(|e| e.trigger == "error recovery: mem_edit")
            .expect("error recovery episode must be extracted");
        assert_eq!(recovery.outcome, EpisodeOutcome::Partial);
        assert_eq!(recovery.to_fact().confidence, 0.7);
    }

    #[test]
    fn failed_edit_followed_by_different_path_edit_is_partial() {
        let entries = vec![
            make_entry(
                "mem_edit",
                "notes/a.md",
                false,
                Some("old_str not found"),
                None,
            ),
            make_entry("mem_edit", "notes/b.md", true, None, Some(10)),
        ];
        let episodes = extract_error_recovery(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        assert_eq!(episodes[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(episodes[0].episode.to_fact().confidence, 0.7);
    }

    #[test]
    fn failed_edit_retried_on_same_path_stays_recovered() {
        let entries = vec![
            make_entry(
                "mem_edit",
                "notes/ev.md",
                false,
                Some("old_str not found"),
                None,
            ),
            make_entry("mem_edit", "notes/ev.md", true, None, Some(10)),
        ];
        let episodes = extract_error_recovery(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        assert_eq!(episodes[0].episode.outcome, EpisodeOutcome::Recovered);
        assert_eq!(episodes[0].episode.to_fact().confidence, 0.9);
    }

    #[test]
    fn failed_edit_with_intervening_read_still_matches_later_same_path_retry() {
        let entries = vec![
            make_entry(
                "mem_edit",
                "notes/ev.md",
                false,
                Some("old_str not found"),
                None,
            ),
            make_entry("mem_read", "notes/ev.md", true, None, Some(22)),
            make_entry("mem_edit", "notes/ev.md", true, None, Some(10)),
        ];
        let episodes = extract_error_recovery(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        assert_eq!(episodes[0].indices, vec![0, 2]);
        assert_eq!(episodes[0].episode.outcome, EpisodeOutcome::Recovered);
        assert_eq!(episodes[0].episode.to_fact().confidence, 0.9);
    }

    #[test]
    fn failed_read_and_empty_path_edit_do_not_falsely_recover() {
        let read_entries = vec![
            make_entry("mem_read", "notes/a.md", false, Some("not found"), None),
            make_entry("mem_read", "notes/b.md", true, None, Some(10)),
        ];
        let read_eps = extract_error_recovery(&read_entries, "test-sid", usize::MAX);
        assert_eq!(read_eps.len(), 1);
        assert_eq!(read_eps[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(read_eps[0].episode.to_fact().confidence, 0.7);

        let empty_entries = vec![
            make_entry("mem_edit", "", false, Some("invalid argument"), None),
            make_entry("mem_edit", "", true, None, Some(10)),
        ];
        let empty_eps = extract_error_recovery(&empty_entries, "test-sid", usize::MAX);
        assert_eq!(empty_eps.len(), 1);
        assert_eq!(empty_eps[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(empty_eps[0].episode.to_fact().confidence, 0.7);
    }

    #[test]
    fn search_diff_and_snapshot_retries_require_matching_unsanitized_identity() {
        let changed_query = vec![
            make_entry("memory_search", "bm25:alpha", false, Some("error"), None),
            make_entry("memory_search", "bm25:beta", true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&changed_query, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);

        let sanitized = crate::audit::sanitized_query_path("bm25", "alpha");
        let sanitized_query = vec![
            make_entry("memory_search", &sanitized, false, Some("error"), None),
            make_entry("memory_search", &sanitized, true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&sanitized_query, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);

        let same_query = vec![
            make_entry("memory_search", "bm25:alpha", false, Some("error"), None),
            make_entry("memory_search", "bm25:alpha", true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&same_query, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Recovered);

        let grep_same_dir = vec![
            make_entry("mem_grep", "notes", false, Some("error"), None),
            make_entry("mem_grep", "notes", true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&grep_same_dir, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.7);

        let pair_ab = crate::audit::diff_audit_path("notes/a.md", "notes/b.md");
        let pair_ac = crate::audit::diff_audit_path("notes/a.md", "notes/c.md");
        let pair_ba = crate::audit::diff_audit_path("notes/b.md", "notes/a.md");
        let pair_delim = crate::audit::diff_audit_path("notes/a.md", "notes/original <-> final.md");
        let pair_coll1 = crate::audit::diff_audit_path("notes/a", "b <-> c");
        let pair_coll2 = crate::audit::diff_audit_path("notes/a <-> b", "c");

        let diff_same_pair = vec![
            make_entry("mem_diff", &pair_ab, false, Some("error"), None),
            make_entry("mem_diff", &pair_ab, true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&diff_same_pair, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Recovered);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.9);

        let diff_shared_operand_still_failing = vec![
            make_entry("mem_diff", &pair_ab, false, Some("error"), None),
            make_entry("mem_diff", &pair_ac, true, None, Some(10)),
            make_entry("mem_diff", &pair_ab, false, Some("error"), None),
        ];
        let eps =
            extract_error_recovery(&diff_shared_operand_still_failing, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.7);

        let diff_shared_operand_then_retry = vec![
            make_entry("mem_diff", &pair_ab, false, Some("error"), None),
            make_entry("mem_diff", &pair_ac, true, None, Some(10)),
            make_entry("mem_diff", &pair_ab, true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&diff_shared_operand_then_retry, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Recovered);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.9);
        assert_eq!(eps[0].indices, vec![0, 2]);

        let diff_swapped_pair = vec![
            make_entry("mem_diff", &pair_ab, false, Some("error"), None),
            make_entry("mem_diff", &pair_ba, true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&diff_swapped_pair, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.7);

        let diff_delim_in_filename = vec![
            make_entry("mem_diff", &pair_delim, false, Some("error"), None),
            make_entry("mem_diff", &pair_delim, true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&diff_delim_in_filename, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Recovered);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.9);

        let diff_delim_collision = vec![
            make_entry("mem_diff", &pair_coll1, false, Some("error"), None),
            make_entry("mem_diff", &pair_coll2, true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&diff_delim_collision, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.7);

        let diff_empty_path = vec![
            make_entry("mem_diff", "", false, Some("error"), None),
            make_entry("mem_diff", "", true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&diff_empty_path, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);
        assert_eq!(eps[0].episode.to_fact().confidence, 0.7);

        let snap_other = vec![
            make_entry("mem_snapshot_restore", "snap-1", false, Some("error"), None),
            make_entry("mem_snapshot_restore", "snap-2", true, None, Some(10)),
        ];
        let eps = extract_error_recovery(&snap_other, "test-sid", usize::MAX);
        assert_eq!(eps[0].episode.outcome, EpisodeOutcome::Partial);
    }

    #[test]
    fn detects_error_recovery() {
        let entries = vec![
            make_entry(
                "mem_write",
                "notes/x.md",
                false,
                Some("already exists"),
                None,
            ),
            make_entry("mem_write", "notes/x.md", true, None, Some(100)),
        ];
        let episodes = extract_error_recovery(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        assert_eq!(episodes[0].episode.outcome, EpisodeOutcome::Recovered);
        assert_eq!(
            episodes[0].indices,
            vec![0, 1],
            "the episode retains the failure and the successful retry"
        );
    }

    #[test]
    fn episode_to_fact() {
        let entries = vec![
            make_entry("memory_search", "bm25:rust config", true, None, Some(3)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
            make_entry("mem_edit", "src/config.rs", true, None, Some(1)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
        ];
        let episodes = extract_edit_cycle(&entries, "test-sid", usize::MAX);
        assert_eq!(episodes.len(), 1);
        let fact = episodes[0].episode.to_fact();
        assert_eq!(fact.category, FactCategory::Episodic);
        assert!(
            fact.title.contains("情景") || fact.content.contains("episodic"),
            "fact title: {} content: {}",
            fact.title,
            &fact.content[..100.min(fact.content.len())]
        );
        assert!(fact.confidence >= 0.9);
    }

    // ── Overlap deduplication ───────────────────────────────────────
    //
    // The four patterns deliberately overlap: one span of audit entries can
    // satisfy two of them, and every episode becomes its own
    // `ConsolidatedFact`, so an undeduplicated overlap writes the same
    // episodic memory twice and spends `max_episodes` / `max_facts` budget
    // that distinct memories should get.

    /// search → read → edit → read satisfies both the edit-verify cycle
    /// (pattern 1) and the general task chain (pattern 4): one span, one
    /// episode, and the more specific pattern keeps it.
    #[test]
    fn extract_episodes_dedups_one_span_to_one_episode() {
        let entries = vec![
            make_entry("memory_search", "bm25:rust config", true, None, Some(3)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
            make_entry("mem_edit", "src/config.rs", true, None, Some(1)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
        ];
        let episodes = extract_episodes(&entries, "test-sid", 3, 10);
        let triggers: Vec<_> = episodes.iter().map(|e| e.trigger.clone()).collect();
        assert_eq!(
            episodes.len(),
            1,
            "one span must not yield two episodes: {triggers:?}"
        );
        assert_eq!(triggers[0], "memory_search bm25:rust config");
    }

    /// Episodes extracted from disjoint entry ranges describe different
    /// memories and must all survive, whatever their length.
    #[test]
    fn extract_episodes_keeps_disjoint_spans() {
        let entries = vec![
            make_entry(
                "mem_write",
                "notes/a.md",
                false,
                Some("already exists"),
                None,
            ),
            make_entry("mem_write", "notes/a.md", true, None, Some(100)),
            // mem_list is chain noise: it separates the two spans below.
            make_entry("mem_list", "", true, None, Some(2)),
            make_entry("mem_read", "notes/b.md", false, Some("transient"), None),
            make_entry("mem_append", "notes/b.md", true, None, Some(50)),
        ];
        let episodes = extract_episodes(&entries, "test-sid", 3, 10);
        let triggers: Vec<_> = episodes.iter().map(|e| e.trigger.clone()).collect();
        assert_eq!(
            episodes.len(),
            2,
            "two disjoint error-recovery spans must both survive: {triggers:?}"
        );
        assert_eq!(triggers[0], "error recovery: mem_write");
        assert_eq!(triggers[1], "error recovery: mem_read");
    }

    /// A shorter episode nested inside a longer one is NOT the same memory.
    /// The `error → retry` recovery is a pattern the generic task chain does
    /// not express: the chain reports `Partial` with an `error_count`, and the
    /// Lesson fact records the failure alone -- neither carries the recovery
    /// sequence, so discarding the nested episode loses information.
    #[test]
    fn extract_episodes_keeps_a_recovery_nested_in_a_task_chain() {
        let entries = vec![
            make_entry(
                "mem_write",
                "notes/x.md",
                false,
                Some("already exists"),
                None,
            ),
            make_entry("mem_write", "notes/x.md", true, None, Some(100)),
            make_entry("mem_read", "notes/y.md", true, None, Some(80)),
            make_entry("mem_append", "notes/y.md", true, None, Some(20)),
        ];
        let episodes = extract_episodes(&entries, "test-sid", 3, 10);
        let triggers: Vec<_> = episodes.iter().map(|e| e.trigger.clone()).collect();
        assert_eq!(
            episodes.len(),
            2,
            "the nested recovery is its own memory: {triggers:?}"
        );
        assert_eq!(triggers[0], "task chain: 4 tools");
        assert_eq!(triggers[1], "error recovery: mem_write");
        assert_eq!(episodes[1].outcome, EpisodeOutcome::Recovered);
        assert_eq!(
            episodes[0].error_count, 1,
            "the failure stays visible in the chain too"
        );
    }

    /// The promote chain keeps only the source read, the scratch write and the
    /// promote itself, so the entries between them can belong to an entirely
    /// separate task. That task shares no call with the promote episode and
    /// must survive: deduplication has to compare the calls an episode
    /// actually retained, never the first..last span it happens to cover.
    #[test]
    fn extract_episodes_keeps_a_disjoint_task_inside_a_promote_span() {
        let entries = promote_span_entries();
        let episodes = extract_episodes(&entries, "test-sid", 3, 10);
        let triggers: Vec<_> = episodes.iter().map(|e| e.trigger.clone()).collect();
        assert_eq!(
            triggers,
            vec![
                "promote: scratch/draft.md -> saved/draft.md".to_string(),
                "task chain: 3 tools".to_string()
            ],
            "the independent task must not be discarded as a duplicate of the promote span"
        );
        let calls: Vec<_> = episodes[1]
            .chain
            .iter()
            .map(|s| (s.tool.as_str(), s.input.as_str()))
            .collect();
        assert_eq!(
            calls,
            vec![
                ("mem_write", "notes/independent.md"),
                ("mem_append", "notes/independent.md"),
                ("mem_read", "notes/other.md"),
            ],
            "the surviving task must be the independent one"
        );
    }

    /// Same skeleton, with the independent task replaced by a failed write and
    /// its successful retry. The recovery episode sits inside the promote span
    /// and inside the general chain's span, yet it is the only record of the
    /// recovery sequence, so all three episodes must survive.
    #[test]
    fn extract_episodes_keeps_a_recovery_inside_a_promote_span() {
        let mut entries = promote_span_entries();
        entries[3] = make_entry(
            "mem_write",
            "notes/independent.md",
            false,
            Some("already exists"),
            None,
        );
        entries[4] = make_entry("mem_write", "notes/independent.md", true, None, Some(40));

        let episodes = extract_episodes(&entries, "test-sid", 3, 10);
        let triggers: Vec<_> = episodes.iter().map(|e| e.trigger.clone()).collect();
        assert!(
            triggers.contains(&"error recovery: mem_write".to_string()),
            "the recovery episode must survive: {triggers:?}"
        );
        assert!(
            triggers.contains(&"promote: scratch/draft.md -> saved/draft.md".to_string()),
            "the promote episode must survive: {triggers:?}"
        );
        assert!(
            triggers.contains(&"task chain: 3 tools".to_string()),
            "the task the recovery belongs to must survive: {triggers:?}"
        );
    }

    /// Deduplication must run before the `max_episodes` truncate, otherwise
    /// duplicates eat the budget and a distinct memory is dropped.
    #[test]
    fn extract_episodes_dedups_before_truncating_to_max_episodes() {
        let entries = vec![
            // Span 1: an edit-verify cycle, which also reads as a task chain.
            make_entry("memory_search", "bm25:rust config", true, None, Some(3)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
            make_entry("mem_edit", "src/config.rs", true, None, Some(1)),
            make_entry("mem_read", "src/config.rs", true, None, Some(200)),
            // Chain noise separates the two spans.
            make_entry("mem_list", "", true, None, Some(2)),
            // Span 2: a plain task chain, no other pattern fires on it.
            make_entry("mem_write", "notes/b1.md", true, None, Some(10)),
            make_entry("mem_append", "notes/b1.md", true, None, Some(10)),
            make_entry("mem_read", "notes/b2.md", true, None, Some(10)),
            make_entry("mem_write", "notes/b3.md", true, None, Some(10)),
        ];
        let episodes = extract_episodes(&entries, "test-sid", 3, 2);
        let triggers: Vec<_> = episodes.iter().map(|e| e.trigger.clone()).collect();
        assert_eq!(
            triggers,
            vec![
                "memory_search bm25:rust config".to_string(),
                "task chain: 4 tools".to_string()
            ],
            "both distinct memories must fit the budget of 2"
        );
        // The surviving task chain must be the *second* span's: on the
        // undeduplicated path the budget is spent on a duplicate of the
        // edit-verify cycle's own entries and this memory is lost.
        assert_eq!(
            episodes[1].chain[0].tool, "mem_write",
            "the second budget slot must hold the distinct span, not a duplicate"
        );
    }

    #[test]
    fn promotions_use_the_last_read_before_the_latest_scratch_write() {
        let entries = [
            ("mem_write", "scratch/early"),
            ("mem_read", "one"),
            ("mem_promote", "early"),
            ("mem_write", "scratch/a"),
            ("mem_read", "two"),
            ("mem_write", "notes/ignore"),
            ("mem_promote", "a"),
            ("mem_promote", "again"),
            ("mem_write", "scratch/b"),
            ("mem_write", "scratch/c"),
            ("mem_read", "three"),
            ("mem_promote", "c"),
        ]
        .map(|(tool, path)| make_entry(tool, path, true, None, None));

        let spans: Vec<_> = extract_promote_chain(&entries, "sid", usize::MAX)
            .into_iter()
            .map(|episode| episode.indices)
            .collect();
        assert_eq!(spans, [vec![1, 3, 6], vec![1, 3, 7], vec![4, 9, 11]]);
    }

    #[test]
    fn equal_edits_at_distinct_positions_keep_their_slots() {
        let cycle = [
            make_entry("mem_grep", "needle", true, None, None),
            make_entry("mem_read", "a", true, None, None),
            make_entry("mem_edit", "a", true, None, None),
            make_entry("mem_read", "a", true, None, None),
            make_entry("mem_list", "", true, None, None),
        ];
        let mut entries = cycle.to_vec();
        entries.extend(cycle);
        entries.extend([
            make_entry("mem_write", "b", true, None, None),
            make_entry("mem_append", "b", true, None, None),
            make_entry("mem_read", "b", true, None, None),
        ]);

        let expected = ["mem_grep needle", "mem_grep needle", "task chain: 3 tools"];
        for limit in [0, 1, 2, 3, 4, usize::MAX] {
            let episodes = extract_episodes(&entries, "sid", 3, limit);
            let triggers: Vec<_> = episodes.iter().map(|e| e.trigger.as_str()).collect();
            assert_eq!(
                triggers,
                expected[..limit.min(expected.len())],
                "limit {limit}"
            );
        }
    }

    #[test]
    fn later_long_chains_outrank_early_matches_without_reordering_ties() {
        let entries = [
            ("mem_read", "first"),
            ("mem_write", "scratch/x"),
            ("mem_promote", "out"),
            ("mem_list", ""),
            ("mem_write", "a"),
            ("mem_read", "b"),
            ("mem_edit", "c"),
            ("mem_read", "d"),
            ("mem_list", ""),
            ("mem_read", "d"),
            ("mem_append", "e"),
            ("mem_read", "f"),
            ("mem_write", "g"),
            ("mem_edit", "h"),
        ]
        .map(|(tool, path)| make_entry(tool, path, true, None, None));

        // The repeated read after the list still ends a chain. The final two
        // chains tie at four calls, ahead of the first three-call promotion.
        let episodes = extract_episodes(&entries, "sid", 3, 2);
        assert_eq!(episodes.len(), 2);
        assert_eq!(episodes[0].chain[0].tool, "mem_write");
        assert_eq!(episodes[1].chain[0].tool, "mem_append");
        assert!(episodes.iter().all(|e| e.chain.len() == 4));
    }

    #[test]
    fn episode_markdown_has_frontmatter() {
        let entries = vec![
            make_entry("memory_search", "bm25:rust", true, None, Some(3)),
            make_entry("mem_read", "src/lib.rs", true, None, Some(100)),
            make_entry("mem_edit", "src/lib.rs", true, None, Some(1)),
            make_entry("mem_read", "src/lib.rs", true, None, Some(100)),
        ];
        let episodes = extract_edit_cycle(&entries, "test-sid", usize::MAX);
        let md = episodes[0].episode.to_markdown();
        assert!(md.starts_with("---\n"));
        assert!(md.contains("outcome: success"));
        assert!(md.contains("## Step 1: memory_search"));
    }
}
