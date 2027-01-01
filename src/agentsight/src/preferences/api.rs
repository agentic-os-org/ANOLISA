//! Framework-free support layer shared by the preference API handlers.
//!
//! The Linux server (`crate::server::preferences`) and the macOS local
//! viewer (`crate::local::server::preferences`) expose the same two
//! endpoints over different app states. Everything that does not need
//! actix types lives here — source selection, the TTL response cache,
//! LLM-result merging and the Markdown export — so both handler sets stay
//! thin and behave identically.

use std::collections::{HashMap, HashSet};
use std::sync::{Mutex, OnceLock};
use std::time::{Duration, Instant, SystemTime, UNIX_EPOCH};

use agentsight_opt::preference::LlmPreference;
use serde::Deserialize;

use super::detector::PreferenceEventRow;
use super::signals::{
    Preference, PreferenceCategory, PreferenceSource, PreferenceStatus, fold_case, is_exclusive_key,
};
use super::{DEFAULT_WINDOW_DAYS, EXPORT_MIN_CONFIDENCE, MAX_WINDOW_DAYS};

// ─── Source selection ────────────────────────────────────────────────────────

/// Requested data source for one preference API call (`?source=` parameter).
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum PreferenceSourceParam {
    /// Prefer genai events, fall back to collected trajectories.
    Auto,
    /// `genai_events.db` only (Linux eBPF pipeline).
    Genai,
    /// `trajectories.db` only (trajectory collector).
    Trajectory,
}

impl PreferenceSourceParam {
    /// Parse the raw query value; `None` means the parameter was omitted.
    ///
    /// # Errors
    /// Returns a human-readable message for unknown values so the handler
    /// can answer 400 instead of silently picking a default.
    pub fn parse(raw: Option<&str>) -> Result<Self, String> {
        match raw.map(str::trim) {
            None | Some("") | Some("auto") => Ok(Self::Auto),
            Some("genai") => Ok(Self::Genai),
            Some("trajectory") => Ok(Self::Trajectory),
            Some(other) => Err(format!(
                "unknown source {other:?}; expected auto, genai or trajectory"
            )),
        }
    }

    /// Wire name, used in cache keys and response bodies.
    pub fn as_str(self) -> &'static str {
        match self {
            Self::Auto => "auto",
            Self::Genai => "genai",
            Self::Trajectory => "trajectory",
        }
    }
}

/// Outcome of `source=auto` selection, decided from cheap availability
/// probes before any analysis runs.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum AutoResolution {
    /// Serve from genai events.
    Genai,
    /// Serve from collected trajectories.
    Trajectory,
    /// Neither store can be read — the request must fail loudly.
    Unavailable,
}

/// Pick the effective source for `source=auto`.
///
/// `genai_row_count` is `None` when the genai store cannot be read at all
/// (missing on Linux, or the platform has no eBPF pipeline). A readable but
/// empty genai window falls back to trajectories when they are available;
/// otherwise it stays on genai so the response keeps the pre-`source` shape
/// (an empty result, not an error).
pub fn resolve_auto(genai_row_count: Option<usize>, trajectory_available: bool) -> AutoResolution {
    match (genai_row_count, trajectory_available) {
        (Some(n), _) if n > 0 => AutoResolution::Genai,
        (_, true) => AutoResolution::Trajectory,
        (Some(_), false) => AutoResolution::Genai,
        (None, false) => AutoResolution::Unavailable,
    }
}

// ─── Request parsing ─────────────────────────────────────────────────────────

/// Query string accepted by both preference endpoints.
#[derive(Debug, Deserialize)]
pub struct PreferencesQuery {
    pub window_days: Option<u32>,
    pub llm: Option<bool>,
    pub source: Option<String>,
}

/// Query string accepted by the turns endpoint (`/api/preferences/turns`).
///
/// Mirrors [`PreferencesQuery`] for `window_days`/`source` but drops `llm`
/// (the turns endpoint serves raw text for the caller to reason over) and
/// adds `limit` to bound how many deduped user turns are returned.
#[derive(Debug, Deserialize)]
pub struct TurnsQuery {
    pub window_days: Option<u32>,
    pub source: Option<String>,
    pub limit: Option<usize>,
}

/// Default number of user turns returned when `limit` is omitted. Capped so a
/// single response stays manageable for an agent to reason over in one pass.
pub const DEFAULT_TURNS_LIMIT: usize = 200;

/// Hard maximum for `limit` — a misbehaving caller must not be able to pull an
/// unbounded blob of raw conversation text out of the API.
pub const MAX_TURNS_LIMIT: usize = 1000;

/// Core turn selection shared by the turns endpoint and the LLM input
/// path: the deduped, trimmed, non-empty user turns of the window,
/// NEWEST-first, so a turn repeated across the window dedupes at its
/// newest position.
///
/// `rows` must already arrive newest-first — the same normalization both
/// source loaders apply: the Linux loader reverses the genai store's
/// chronological rows, and the trajectory source orders the flattened window
/// by turn timestamps across documents. Both turns
/// handlers pass the normalized rows straight through.
fn select_newest_unique_turns<'a>(
    rows: impl Iterator<Item = &'a PreferenceEventRow>,
) -> Vec<String> {
    let mut seen: HashSet<String> = HashSet::new();
    rows.filter_map(|r| r.user_text.clone())
        .map(|s| s.trim().to_string())
        .filter(|s| !s.is_empty())
        .filter(|s| seen.insert(s.clone()))
        .collect()
}

/// Select the turns-endpoint response list: the deduped, trimmed, non-empty
/// user turns of the window, at most `requested_limit` of them (default
/// [`DEFAULT_TURNS_LIMIT`], capped at [`MAX_TURNS_LIMIT`]).
///
/// Iteration order is the response order, so `take(limit)` keeps the
/// NEWEST slice of an over-limit window, per the endpoint's documented
/// "newest unique turns first" contract.
pub fn select_unique_turns<'a>(
    rows: impl Iterator<Item = &'a PreferenceEventRow>,
    requested_limit: Option<usize>,
) -> Vec<String> {
    let limit = requested_limit
        .unwrap_or(DEFAULT_TURNS_LIMIT)
        .clamp(1, MAX_TURNS_LIMIT);
    select_newest_unique_turns(rows)
        .into_iter()
        .take(limit)
        .collect()
}

/// Select the LLM layer's input turns: the same deduped, trimmed selection
/// the turns endpoint reports (the endpoint documents handing back "the
/// same text the `llm=true` path feeds to the server-side LLM"), reversed
/// into chronological order so the analysis prompt's "most recent last"
/// label is true. Unlike the endpoint there is no count limit — the
/// prompt's own compaction budget (per-turn and total character caps in
/// `agentsight_opt::preference::build_analysis_input`) bounds how much of
/// the window survives, dropping the OLDEST turns when it does not fit.
pub fn llm_input_turns<'a>(rows: impl Iterator<Item = &'a PreferenceEventRow>) -> Vec<String> {
    let mut turns = select_newest_unique_turns(rows);
    turns.reverse();
    turns
}

/// Clamp the requested window into `1..=MAX_WINDOW_DAYS`, defaulting to
/// [`DEFAULT_WINDOW_DAYS`].
pub fn clamp_window_days(requested: Option<u32>) -> u32 {
    requested
        .unwrap_or(DEFAULT_WINDOW_DAYS)
        .clamp(1, MAX_WINDOW_DAYS)
}

/// Window start in epoch nanoseconds: now − `window_days`. Clamped at 0 so
/// a misbehaving system clock cannot produce a negative bound that silently
/// degrades the query into a full-table scan of all history.
pub fn window_start_ns(window_days: u32) -> i64 {
    // Defensive conversion mirrors the collector's `now_ns()`: nanoseconds
    // overflow i64 in year 2262, and a pre-epoch clock yields 0 instead of
    // a panic or wraparound.
    let now_ns = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| i64::try_from(d.as_nanos()).unwrap_or(i64::MAX))
        .unwrap_or(0);
    now_ns
        .saturating_sub(i64::from(window_days) * 86_400 * 1_000_000_000)
        .max(0)
}

// ─── In-process TTL cache ────────────────────────────────────────────────────

/// How long one computed response stays valid.
const CACHE_TTL: Duration = Duration::from_secs(600);

/// Cache key: (window_days, llm, requested source). Keying on the requested
/// (not the resolved) source keeps `auto` responsive to a store appearing
/// mid-TTL only via expiry, which is acceptable for a 10-minute cache.
pub type CacheKey = (u32, bool, PreferenceSourceParam);

struct CacheEntry {
    at: Instant,
    body: serde_json::Value,
}

/// Lazily initialized process-wide cache. A plain `Mutex<HashMap>` is enough:
/// the key space is tiny (window_days ∈ 1..=30 × llm ∈ {false, true} ×
/// three sources).
fn cache() -> &'static Mutex<HashMap<CacheKey, CacheEntry>> {
    static CACHE: OnceLock<Mutex<HashMap<CacheKey, CacheEntry>>> = OnceLock::new();
    CACHE.get_or_init(|| Mutex::new(HashMap::new()))
}

/// Fetch a still-valid cached response body for `key`, if any.
pub fn cache_get(key: CacheKey) -> Option<serde_json::Value> {
    let guard = cache().lock().unwrap_or_else(|e| e.into_inner());
    guard
        .get(&key)
        .filter(|entry| entry.at.elapsed() < CACHE_TTL)
        .map(|entry| entry.body.clone())
}

/// Store a freshly computed response body under `key`.
pub fn cache_put(key: CacheKey, body: serde_json::Value) {
    let mut guard = cache().lock().unwrap_or_else(|e| e.into_inner());
    // Drop stale entries in passing — the map never exceeds 180 keys anyway.
    guard.retain(|_, entry| entry.at.elapsed() < CACHE_TTL);
    guard.insert(
        key,
        CacheEntry {
            at: Instant::now(),
            body,
        },
    );
}

// ─── LLM result merging ──────────────────────────────────────────────────────

/// Confidence assigned to LLM findings — informative but not rule-verified.
pub const LLM_CONFIDENCE: f64 = 0.7;

/// Per-field character cap applied to LLM-produced key/value/rationale — a
/// misbehaving model must not be able to bloat the response body.
pub const MAX_LLM_FIELD_CHARS: usize = 128;

/// Fold validated LLM findings into the rule results. Tuples the rule layer
/// already reported keep their rule provenance (evidence beats inference), and
/// any matching rule entry is marked LLM-corroborated so conflict detection
/// keeps its strength even when rule evidence alone was weak. Duplicate
/// findings within the LLM output itself are dropped too, comparing full
/// trimmed, uncapped strings before applying the [`MAX_LLM_FIELD_CHARS`]
/// display cap (case-insensitively on keys and exclusive-key values, and
/// case-sensitively on non-exclusive values so identifiers like tool names keep
/// distinct casing and whitespace).
pub fn merge_llm_preferences(prefs: &mut Vec<Preference>, findings: Vec<LlmPreference>) {
    for finding in findings {
        let Some(category) = PreferenceCategory::parse(finding.category.trim()) else {
            log::debug!(
                "Preference API: dropping LLM finding with unknown category {:?}",
                finding.category
            );
            continue;
        };
        let raw_key = finding.key.trim();
        let raw_value = finding.value.trim();
        if raw_key.is_empty() || raw_value.is_empty() {
            continue;
        }
        let key_norm = fold_case(raw_key);
        let value_norm = is_exclusive_key(raw_key).then(|| fold_case(raw_value));
        let mut matched = false;
        for existing in prefs.iter_mut() {
            let value_matches = match &value_norm {
                Some(norm) => fold_case(existing.compare_value()) == *norm,
                None => existing.compare_value() == raw_value,
            };
            if existing.category == category
                && fold_case(existing.compare_key()) == key_norm
                && value_matches
            {
                if existing.source == PreferenceSource::Rule {
                    existing.llm_corroborated = true;
                }
                matched = true;
            }
        }
        if matched {
            continue;
        }
        let (key, full_key) = cap_llm_field_with_full(raw_key);
        let (value, full_value) = cap_llm_field_with_full(raw_value);
        let rationale = cap_llm_field(finding.rationale.trim());
        prefs.push(Preference {
            category,
            key,
            value,
            confidence: LLM_CONFIDENCE,
            evidence_count: 1,
            source: PreferenceSource::Llm,
            status: PreferenceStatus::Active,
            sample_evidence: if rationale.is_empty() {
                Vec::new()
            } else {
                vec![rationale]
            },
            llm_corroborated: false,
            full_key,
            full_value,
        });
    }
}

/// Cap an LLM-produced field at [`MAX_LLM_FIELD_CHARS`] characters
/// (char-boundary safe; an ellipsis marks the cut), returning the uncapped
/// full string alongside when truncation occurred.
fn cap_llm_field_with_full(text: &str) -> (String, Option<String>) {
    if text.chars().count() <= MAX_LLM_FIELD_CHARS {
        return (text.to_string(), None);
    }
    let mut out: String = text.chars().take(MAX_LLM_FIELD_CHARS).collect();
    out.push('…');
    (out, Some(text.to_string()))
}

/// Cap an LLM-produced field at [`MAX_LLM_FIELD_CHARS`] characters
/// (char-boundary safe; an ellipsis marks the cut).
fn cap_llm_field(text: &str) -> String {
    cap_llm_field_with_full(text).0
}

// ─── Markdown export ─────────────────────────────────────────────────────────

/// Render the Markdown export: category-grouped bullets, restricted to
/// confident (≥ [`EXPORT_MIN_CONFIDENCE`]) active entries.
pub fn render_markdown(prefs: &[Preference]) -> String {
    let mut out = String::from("## User Preferences\n");
    let mut any = false;
    for category in [
        PreferenceCategory::Communication,
        PreferenceCategory::Workflow,
        PreferenceCategory::Technical,
    ] {
        let entries: Vec<&Preference> = prefs
            .iter()
            .filter(|p| {
                p.category == category
                    && p.status == PreferenceStatus::Active
                    && p.confidence >= EXPORT_MIN_CONFIDENCE
            })
            .collect();
        if entries.is_empty() {
            continue;
        }
        any = true;
        out.push_str(&format!("\n### {}\n\n", capitalize(category.as_str())));
        for p in entries {
            out.push_str(&format!(
                "- **{}**: {} _(confidence {:.2}, {} observation{})_\n",
                escape_markdown(&p.key),
                escape_markdown(&p.value),
                p.confidence,
                p.evidence_count,
                if p.evidence_count == 1 { "" } else { "s" },
            ));
        }
    }
    if !any {
        out.push_str("\n_No high-confidence preferences detected in this window._\n");
    }
    out
}

fn capitalize(s: &str) -> String {
    let mut chars = s.chars();
    match chars.next() {
        Some(first) => first.to_uppercase().collect::<String>() + chars.as_str(),
        None => String::new(),
    }
}

/// Minimal Markdown escaping for free-form text (keys/values include tool
/// names lifted straight from captured traffic): collapse line breaks into
/// single spaces so every preference stays on one bullet line, and
/// backslash-prefix every character that could open emphasis, links, headings,
/// raw HTML, blockquotes, strikethrough, or table cells and break the exported
/// document structure.
fn escape_markdown(text: &str) -> String {
    let mut out = String::with_capacity(text.len());
    let mut chars = text.chars().peekable();
    while let Some(c) = chars.next() {
        match c {
            '\r' => {
                if chars.peek() == Some(&'\n') {
                    chars.next();
                }
                out.push(' ');
            }
            '\n' | '\u{2028}' | '\u{2029}' => out.push(' '),
            '\\' | '`' | '*' | '_' | '{' | '}' | '[' | ']' | '(' | ')' | '#' | '+' | '-' | '!'
            | '<' | '>' | '~' | '|' => {
                out.push('\\');
                out.push(c);
            }
            _ => out.push(c),
        }
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    fn pref(
        category: PreferenceCategory,
        key: &str,
        value: &str,
        confidence: f64,
        status: PreferenceStatus,
    ) -> Preference {
        Preference {
            category,
            key: key.to_string(),
            value: value.to_string(),
            confidence,
            evidence_count: 5,
            source: PreferenceSource::Rule,
            status,
            sample_evidence: Vec::new(),
            llm_corroborated: false,
            full_key: None,
            full_value: None,
        }
    }

    #[test]
    fn source_param_parses_known_values_and_rejects_unknown() {
        assert_eq!(
            PreferenceSourceParam::parse(None),
            Ok(PreferenceSourceParam::Auto)
        );
        assert_eq!(
            PreferenceSourceParam::parse(Some("")),
            Ok(PreferenceSourceParam::Auto)
        );
        assert_eq!(
            PreferenceSourceParam::parse(Some("auto")),
            Ok(PreferenceSourceParam::Auto)
        );
        assert_eq!(
            PreferenceSourceParam::parse(Some("genai")),
            Ok(PreferenceSourceParam::Genai)
        );
        assert_eq!(
            PreferenceSourceParam::parse(Some(" trajectory ")),
            Ok(PreferenceSourceParam::Trajectory)
        );
        let err = PreferenceSourceParam::parse(Some("ebpf")).unwrap_err();
        assert!(err.contains("ebpf"), "message names the bad value: {err}");
    }

    #[test]
    fn auto_prefers_populated_genai_and_falls_back_in_order() {
        // Populated genai window wins even when trajectories exist.
        assert_eq!(resolve_auto(Some(3), true), AutoResolution::Genai);
        assert_eq!(resolve_auto(Some(3), false), AutoResolution::Genai);
        // Empty or unreadable genai falls back when trajectories exist.
        assert_eq!(resolve_auto(Some(0), true), AutoResolution::Trajectory);
        assert_eq!(resolve_auto(None, true), AutoResolution::Trajectory);
        // Readable-but-empty genai without trajectories keeps the legacy
        // empty-result behavior instead of erroring.
        assert_eq!(resolve_auto(Some(0), false), AutoResolution::Genai);
        // Nothing to read at all.
        assert_eq!(resolve_auto(None, false), AutoResolution::Unavailable);
    }

    #[test]
    fn window_days_is_clamped_to_bounds() {
        assert_eq!(clamp_window_days(None), DEFAULT_WINDOW_DAYS);
        assert_eq!(clamp_window_days(Some(0)), 1);
        assert_eq!(clamp_window_days(Some(14)), 14);
        assert_eq!(clamp_window_days(Some(365)), MAX_WINDOW_DAYS);
    }

    #[test]
    fn merge_keeps_rule_entries_and_validates_llm_rows() {
        let mut prefs = vec![pref(
            PreferenceCategory::Technical,
            "testing",
            "require_tests",
            0.8,
            PreferenceStatus::Active,
        )];
        let findings = vec![
            // Duplicate of the rule entry: dropped.
            LlmPreference {
                category: "technical".to_string(),
                key: "testing".to_string(),
                value: "require_tests".to_string(),
                rationale: "asks for tests".to_string(),
            },
            // Unknown category: dropped.
            LlmPreference {
                category: "style".to_string(),
                key: "tone".to_string(),
                value: "casual".to_string(),
                rationale: String::new(),
            },
            // New finding: merged with LLM provenance.
            LlmPreference {
                category: "communication".to_string(),
                key: "verbosity".to_string(),
                value: "concise".to_string(),
                rationale: "repeatedly asks for short answers".to_string(),
            },
        ];
        merge_llm_preferences(&mut prefs, findings);
        assert_eq!(prefs.len(), 2);
        assert_eq!(prefs[0].source, PreferenceSource::Rule);
        let added = &prefs[1];
        assert_eq!(added.source, PreferenceSource::Llm);
        assert_eq!(added.confidence, LLM_CONFIDENCE);
        assert_eq!(
            added.sample_evidence,
            vec!["repeatedly asks for short answers"]
        );
    }

    #[test]
    fn markdown_export_groups_and_filters() {
        let prefs = vec![
            pref(
                PreferenceCategory::Communication,
                "language",
                "chinese",
                0.9,
                PreferenceStatus::Active,
            ),
            // Below the export threshold: hidden.
            pref(
                PreferenceCategory::Workflow,
                "workflow_style",
                "plan_first",
                0.3,
                PreferenceStatus::Active,
            ),
            // Conflicting: hidden.
            pref(
                PreferenceCategory::Communication,
                "language",
                "english",
                0.9,
                PreferenceStatus::Conflicting,
            ),
            pref(
                PreferenceCategory::Technical,
                "testing",
                "require_tests",
                0.7,
                PreferenceStatus::Active,
            ),
        ];
        let md = render_markdown(&prefs);
        assert!(md.starts_with("## User Preferences\n"));
        assert!(md.contains("### Communication"));
        assert!(md.contains("- **language**: chinese"));
        assert!(md.contains("### Technical"));
        // Snake_case values pick up the underscore escape.
        assert!(md.contains("- **testing**: require\\_tests"));
        assert!(!md.contains("plan_first"));
        assert!(!md.contains("english"));
        assert!(!md.contains("### Workflow"));
    }

    #[test]
    fn markdown_escapes_special_characters() {
        let prefs = vec![pref(
            PreferenceCategory::Technical,
            "preferred_tool",
            "evil*[tool](x) #1 `rm`!",
            0.9,
            PreferenceStatus::Active,
        )];
        let md = render_markdown(&prefs);
        assert!(md.contains("- **preferred\\_tool**: evil\\*\\[tool\\]\\(x\\) \\#1 \\`rm\\`\\!"));
        // The raw link/emphasis syntax must not survive.
        assert!(!md.contains("[tool](x)"));
    }

    #[test]
    fn markdown_keeps_multiline_values_single_line_and_escapes_html_and_gfm() {
        let prefs = vec![pref(
            PreferenceCategory::Communication,
            "response\nstyle",
            "concise\r\n> quoted\n<!-- hidden --> <script>x</script> ~~strike~~ a|b\u{2028}end",
            0.9,
            PreferenceStatus::Active,
        )];
        let md = render_markdown(&prefs);
        let bullet_lines: Vec<&str> = md.lines().filter(|line| line.starts_with("- ")).collect();
        assert_eq!(bullet_lines.len(), 1, "must stay one bullet line: {md:?}");
        let line = bullet_lines[0];
        assert!(
            line.contains("- **response style**: ")
                && line.ends_with("_(confidence 0.90, 5 observations)_"),
            "confidence suffix must stay attached to the same bullet: {line:?}"
        );
        assert!(
            !md.contains("\n> ") && !md.contains("<!--") && !md.contains("<script>"),
            "raw HTML and blockquotes must be escaped: {md:?}"
        );
        assert!(
            line.contains("\\> quoted")
                && line.contains("\\<\\!\\-\\- hidden \\-\\-\\>")
                && line.contains("\\<script\\>x\\</script\\>")
                && line.contains("\\~\\~strike\\~\\~")
                && line.contains("a\\|b end"),
            "expected escaped HTML/GFM/newline output, got: {line:?}"
        );
    }

    #[test]
    fn markdown_collapses_crlf_and_paragraph_separators_without_doubling_spaces() {
        assert_eq!(
            escape_markdown("line1\r\nline2\rline3\u{2029}line4"),
            "line1 line2 line3 line4"
        );
        assert_eq!(
            escape_markdown("<https://example.invalid> | ~~old~~ > quote"),
            "\\<https://example.invalid\\> \\| \\~\\~old\\~\\~ \\> quote"
        );
    }

    #[test]
    fn markdown_export_handles_empty_window() {
        let md = render_markdown(&[]);
        assert!(md.starts_with("## User Preferences\n"));
        assert!(md.contains("_No high-confidence preferences detected"));
    }

    #[test]
    fn merge_caps_overlong_llm_fields() {
        let mut prefs = Vec::new();
        let findings = vec![LlmPreference {
            category: "technical".to_string(),
            key: "k".repeat(MAX_LLM_FIELD_CHARS * 2),
            value: "值".repeat(MAX_LLM_FIELD_CHARS * 2),
            rationale: "r".repeat(MAX_LLM_FIELD_CHARS * 2),
        }];
        merge_llm_preferences(&mut prefs, findings);
        assert_eq!(prefs.len(), 1);
        let p = &prefs[0];
        // Capped at the limit plus the ellipsis, on char boundaries.
        assert_eq!(p.key.chars().count(), MAX_LLM_FIELD_CHARS + 1);
        assert!(p.key.ends_with('…'));
        assert_eq!(p.value.chars().count(), MAX_LLM_FIELD_CHARS + 1);
        assert!(p.value.ends_with('…'));
        assert_eq!(
            p.sample_evidence[0].chars().count(),
            MAX_LLM_FIELD_CHARS + 1
        );

        // Short fields pass through untouched.
        assert_eq!(cap_llm_field("short"), "short");
    }

    #[test]
    fn llm_exclusive_value_conflicts_with_rule() {
        use super::super::aggregator;

        // Rule layer saw Chinese (5 observations); the LLM reports English.
        let mut prefs = vec![pref(
            PreferenceCategory::Communication,
            "language",
            "chinese",
            0.8,
            PreferenceStatus::Active,
        )];
        let findings = vec![LlmPreference {
            category: "communication".to_string(),
            key: "language".to_string(),
            value: "english".to_string(),
            rationale: "several turns are written in English".to_string(),
        }];
        merge_llm_preferences(&mut prefs, findings);
        aggregator::mark_conflicts(&mut prefs);
        assert_eq!(prefs.len(), 2);
        assert!(
            prefs
                .iter()
                .all(|p| p.status == PreferenceStatus::Conflicting),
            "both sources of an exclusive key must be flagged"
        );
    }

    #[test]
    fn llm_same_value_with_different_case_dedups_and_stays_active() {
        use super::super::aggregator;

        let mut prefs = vec![pref(
            PreferenceCategory::Communication,
            "language",
            "chinese",
            0.8,
            PreferenceStatus::Active,
        )];
        let findings = vec![LlmPreference {
            category: "communication".to_string(),
            key: "language".to_string(),
            value: "Chinese".to_string(),
            rationale: "user writes in Chinese".to_string(),
        }];

        merge_llm_preferences(&mut prefs, findings);
        aggregator::mark_conflicts(&mut prefs);

        assert_eq!(prefs.len(), 1);
        assert_eq!(prefs[0].source, PreferenceSource::Rule);
        assert_eq!(prefs[0].status, PreferenceStatus::Active);
        assert!(render_markdown(&prefs).contains("- **language**: chinese"));
    }

    #[test]
    fn llm_mixed_case_category_and_key_are_accepted_and_deduped() {
        use super::super::aggregator;

        let mut prefs = vec![pref(
            PreferenceCategory::Communication,
            "language",
            "chinese",
            0.8,
            PreferenceStatus::Active,
        )];
        let findings = vec![
            LlmPreference {
                category: "Communication".to_string(),
                key: "Language".to_string(),
                value: "Chinese".to_string(),
                rationale: "user writes in Chinese".to_string(),
            },
            LlmPreference {
                category: "Communication".to_string(),
                key: "tone".to_string(),
                value: "direct".to_string(),
                rationale: "prefers direct answers".to_string(),
            },
        ];

        merge_llm_preferences(&mut prefs, findings);
        aggregator::mark_conflicts(&mut prefs);

        assert_eq!(prefs.len(), 2);
        assert_eq!(prefs[0].source, PreferenceSource::Rule);
        assert_eq!(prefs[0].status, PreferenceStatus::Active);
        assert_eq!(prefs[1].category, PreferenceCategory::Communication);
        assert_eq!(prefs[1].key, "tone");
        assert_eq!(prefs[1].value, "direct");
        assert_eq!(prefs[1].source, PreferenceSource::Llm);
    }

    #[test]
    fn llm_corroborating_weak_rule_preserves_language_conflict() {
        use super::super::aggregator;

        let mut weak_rule = pref(
            PreferenceCategory::Communication,
            "language",
            "chinese",
            0.2,
            PreferenceStatus::Active,
        );
        weak_rule.evidence_count = 1;
        let mut prefs = vec![weak_rule];

        let findings = vec![
            LlmPreference {
                category: "communication".to_string(),
                key: "language".to_string(),
                value: "Chinese".to_string(),
                rationale: "user writes in Chinese".to_string(),
            },
            LlmPreference {
                category: "communication".to_string(),
                key: "language".to_string(),
                value: "English".to_string(),
                rationale: "also writes in English".to_string(),
            },
        ];

        merge_llm_preferences(&mut prefs, findings);
        aggregator::mark_conflicts(&mut prefs);

        assert_eq!(prefs.len(), 2);
        assert_eq!(prefs[0].source, PreferenceSource::Rule);
        assert_eq!(prefs[0].evidence_count, 1);
        assert!(
            prefs
                .iter()
                .all(|p| p.status == PreferenceStatus::Conflicting),
            "corroborated weak rule row and conflicting LLM row must both conflict"
        );

        let serialized = serde_json::to_value(&prefs[0]).expect("serialize preference");
        let obj = serialized.as_object().expect("JSON object");
        assert!(!obj.contains_key("llm_corroborated"));
        assert!(!obj.contains_key("full_key"));
        assert!(!obj.contains_key("full_value"));
    }

    #[test]
    fn llm_conflicting_value_with_mixed_case_key_flags_both() {
        use super::super::aggregator;

        let mut prefs = vec![pref(
            PreferenceCategory::Communication,
            "language",
            "chinese",
            0.8,
            PreferenceStatus::Active,
        )];
        let findings = vec![LlmPreference {
            category: "communication".to_string(),
            key: "Language".to_string(),
            value: "English".to_string(),
            rationale: "switches to English".to_string(),
        }];

        merge_llm_preferences(&mut prefs, findings);
        aggregator::mark_conflicts(&mut prefs);

        assert_eq!(prefs.len(), 2);
        assert!(
            prefs
                .iter()
                .all(|p| p.status == PreferenceStatus::Conflicting),
            "mixed-case exclusive key conflict must flag both entries"
        );
    }

    #[test]
    fn merge_deduplicates_duplicate_llm_findings_case_insensitively() {
        let mut prefs = Vec::new();
        let findings = vec![
            LlmPreference {
                category: "Communication".to_string(),
                key: "language".to_string(),
                value: "Chinese".to_string(),
                rationale: "first".to_string(),
            },
            LlmPreference {
                category: "communication".to_string(),
                key: "Language".to_string(),
                value: "chinese".to_string(),
                rationale: "second".to_string(),
            },
        ];

        merge_llm_preferences(&mut prefs, findings);
        assert_eq!(prefs.len(), 1);
        assert_eq!(prefs[0].value, "Chinese");
    }

    #[test]
    fn merge_deduplicates_unicode_case_folded_exclusive_values() {
        use super::super::aggregator;

        let mut prefs = Vec::new();
        let findings = vec![
            LlmPreference {
                category: "communication".to_string(),
                key: "language".to_string(),
                value: "ΟΣ".to_string(),
                rationale: "first".to_string(),
            },
            LlmPreference {
                category: "communication".to_string(),
                key: "language".to_string(),
                value: "οσ".to_string(),
                rationale: "second".to_string(),
            },
        ];

        merge_llm_preferences(&mut prefs, findings);
        aggregator::mark_conflicts(&mut prefs);

        assert_eq!(prefs.len(), 1);
        assert_eq!(prefs[0].status, PreferenceStatus::Active);
    }

    #[test]
    fn merge_preserves_case_sensitive_non_exclusive_values() {
        let mut prefs = vec![pref(
            PreferenceCategory::Technical,
            "preferred_tool",
            "Read",
            0.8,
            PreferenceStatus::Active,
        )];
        let findings = vec![
            LlmPreference {
                category: "technical".to_string(),
                key: "preferred_tool".to_string(),
                value: "read".to_string(),
                rationale: "lowercase tool".to_string(),
            },
            LlmPreference {
                category: "technical".to_string(),
                key: "Preferred_Tool".to_string(),
                value: "Read".to_string(),
                rationale: "duplicate of rule tool".to_string(),
            },
        ];

        merge_llm_preferences(&mut prefs, findings);
        assert_eq!(prefs.len(), 2);
        assert_eq!(prefs[0].source, PreferenceSource::Rule);
        assert_eq!(prefs[0].value, "Read");
        assert_eq!(prefs[1].source, PreferenceSource::Llm);
        assert_eq!(prefs[1].value, "read");
        assert!(prefs.iter().all(|p| p.status == PreferenceStatus::Active));

        // Rule rows preserve verbatim whitespace in tool identifiers, so a
        // padded tool name must not collapse with a trimmed LLM tool name.
        let mut padded_prefs = vec![pref(
            PreferenceCategory::Technical,
            "preferred_tool",
            " Read ",
            0.8,
            PreferenceStatus::Active,
        )];
        merge_llm_preferences(
            &mut padded_prefs,
            vec![LlmPreference {
                category: "technical".to_string(),
                key: "preferred_tool".to_string(),
                value: "Read".to_string(),
                rationale: "unpadded tool".to_string(),
            }],
        );
        assert_eq!(padded_prefs.len(), 2);
        assert_eq!(padded_prefs[0].value, " Read ");
        assert_eq!(padded_prefs[1].value, "Read");
    }

    #[test]
    fn merge_compares_overlong_fields_before_truncation() {
        use super::super::aggregator;

        let mut prefs = Vec::new();
        let val_ax = format!("{}x", "a".repeat(MAX_LLM_FIELD_CHARS));
        let val_ay = format!("{}y", "a".repeat(MAX_LLM_FIELD_CHARS));
        let val_ax_dup = format!("{}X", "A".repeat(MAX_LLM_FIELD_CHARS));
        let findings = vec![
            LlmPreference {
                category: "communication".to_string(),
                key: "language".to_string(),
                value: val_ax,
                rationale: "first long value".to_string(),
            },
            LlmPreference {
                category: "communication".to_string(),
                key: "language".to_string(),
                value: val_ay,
                rationale: "second long value".to_string(),
            },
            LlmPreference {
                category: "communication".to_string(),
                key: "language".to_string(),
                value: val_ax_dup,
                rationale: "case-equivalent duplicate of first".to_string(),
            },
        ];

        merge_llm_preferences(&mut prefs, findings);
        aggregator::mark_conflicts(&mut prefs);

        assert_eq!(prefs.len(), 2);
        assert_eq!(prefs[0].sample_evidence, vec!["first long value"]);
        assert_eq!(prefs[1].sample_evidence, vec!["second long value"]);
        assert!(
            prefs
                .iter()
                .all(|p| p.status == PreferenceStatus::Conflicting)
        );
        for p in &prefs {
            assert_eq!(p.value.chars().count(), MAX_LLM_FIELD_CHARS + 1);
            assert!(p.value.ends_with('…'));
            let serialized = serde_json::to_value(p).expect("serialize preference");
            let obj = serialized.as_object().expect("JSON object");
            assert!(!obj.contains_key("full_key"));
            assert!(!obj.contains_key("full_value"));
        }

        let mut key_prefs = Vec::new();
        let key_1 = format!("{}1", "k".repeat(MAX_LLM_FIELD_CHARS));
        let key_2 = format!("{}2", "k".repeat(MAX_LLM_FIELD_CHARS));
        let key_1_dup = format!("{}1", "K".repeat(MAX_LLM_FIELD_CHARS));
        let key_findings = vec![
            LlmPreference {
                category: "technical".to_string(),
                key: key_1,
                value: "v".to_string(),
                rationale: "k1".to_string(),
            },
            LlmPreference {
                category: "technical".to_string(),
                key: key_2,
                value: "v".to_string(),
                rationale: "k2".to_string(),
            },
            LlmPreference {
                category: "technical".to_string(),
                key: key_1_dup,
                value: "v".to_string(),
                rationale: "k1 dup".to_string(),
            },
        ];

        merge_llm_preferences(&mut key_prefs, key_findings);
        assert_eq!(key_prefs.len(), 2);
        assert_eq!(key_prefs[0].sample_evidence, vec!["k1"]);
        assert_eq!(key_prefs[1].sample_evidence, vec!["k2"]);

        // Rule-vs-LLM overlong preferred_tool comparison also uses full values.
        let tool_1 = format!("{}1", "t".repeat(MAX_LLM_FIELD_CHARS));
        let tool_2 = format!("{}2", "t".repeat(MAX_LLM_FIELD_CHARS));
        let mut rule_prefs = vec![pref(
            PreferenceCategory::Technical,
            "preferred_tool",
            &tool_1,
            0.8,
            PreferenceStatus::Active,
        )];
        merge_llm_preferences(
            &mut rule_prefs,
            vec![
                LlmPreference {
                    category: "technical".to_string(),
                    key: "preferred_tool".to_string(),
                    value: tool_2,
                    rationale: "distinct long tool".to_string(),
                },
                LlmPreference {
                    category: "technical".to_string(),
                    key: "preferred_tool".to_string(),
                    value: tool_1,
                    rationale: "duplicate long tool".to_string(),
                },
            ],
        );
        assert_eq!(rule_prefs.len(), 2);
        assert_eq!(rule_prefs[1].sample_evidence, vec!["distinct long tool"]);
    }

    #[test]
    fn cache_round_trips_within_ttl_and_keys_on_source() {
        let key = (29, true, PreferenceSourceParam::Trajectory);
        assert!(cache_get(key).is_none());
        cache_put(key, serde_json::json!({"analyzed_events": 1}));
        assert_eq!(
            cache_get(key),
            Some(serde_json::json!({"analyzed_events": 1}))
        );
        // The same window/llm pair under a different source is a miss.
        assert!(cache_get((29, true, PreferenceSourceParam::Genai)).is_none());
    }

    // ─── turns selection ────────────────────────────────────────────────────

    fn turn_row(id: i64, text: &str) -> PreferenceEventRow {
        PreferenceEventRow {
            id,
            session_id: Some(format!("s-{id}")),
            conversation_id: Some(format!("c-{id}")),
            timestamp_ns: Some(id * 60_000_000_000),
            user_text: Some(text.to_string()),
            tool_names: Vec::new(),
        }
    }

    #[test]
    fn turns_selection_keeps_the_newest_slice_newest_first() {
        // The audit scenario: five turns one minute apart, limit=3 — the
        // newest three, newest first. The pre-fix Linux handler iterated its
        // chronological rows forward and answered one/two/three instead.
        let rows: Vec<PreferenceEventRow> =
            (1..=5).map(|i| turn_row(i, &format!("turn {i}"))).collect();
        let turns = select_unique_turns(rows.iter().rev(), Some(3));
        assert_eq!(turns, vec!["turn 5", "turn 4", "turn 3"]);
    }

    #[test]
    fn turns_selection_dedupes_at_the_newest_position_and_trims() {
        let rows = [
            turn_row(1, "always run tests"),
            turn_row(2, "  always run tests  "),
            turn_row(3, "prefer concise replies"),
        ];
        // Newest-first input: the duplicate collapses onto its newest slot.
        let turns = select_unique_turns(rows.iter().rev(), None);
        assert_eq!(turns, vec!["prefer concise replies", "always run tests"]);
    }

    #[test]
    fn turns_selection_skips_rows_without_usable_text() {
        let rows = [
            turn_row(1, ""),
            turn_row(2, "   "),
            turn_row(3, "real turn"),
        ];
        let turns = select_unique_turns(rows.iter().rev(), Some(10));
        assert_eq!(turns, vec!["real turn"]);
    }

    #[test]
    fn turns_limit_defaults_to_200_and_caps_at_1000() {
        // More unique turns than the hard cap, so both bounds are observable.
        let chronological: Vec<PreferenceEventRow> = (1..=1005)
            .map(|i| turn_row(i, &format!("turn {i}")))
            .collect();
        assert_eq!(
            select_unique_turns(chronological.iter().rev(), None).len(),
            DEFAULT_TURNS_LIMIT
        );
        assert_eq!(
            select_unique_turns(chronological.iter().rev(), Some(5000)).len(),
            MAX_TURNS_LIMIT
        );
    }

    #[test]
    fn turns_selection_is_identical_for_both_source_row_orders() {
        // Twin consistency at the shared level: the genai store yields
        // chronological rows (the Linux handler reverses them before
        // calling) while the trajectory source yields newest-first rows
        // (the macOS handler passes them through) — both must select the
        // same newest slice in the same order. The macOS twin is cfg-gated
        // off Linux, so its handler cannot run there; this pins the shared
        // contract both handlers call.
        let texts = [
            "plan first",
            "write tests",
            "keep it short",
            "use rust",
            "be concise",
        ];
        let chronological: Vec<PreferenceEventRow> = texts
            .iter()
            .enumerate()
            .map(|(i, t)| turn_row(i as i64 + 1, t))
            .collect();
        let mut newest_first = chronological.clone();
        newest_first.reverse();
        assert_eq!(
            select_unique_turns(chronological.iter().rev(), Some(3)),
            select_unique_turns(newest_first.iter(), Some(3)),
            "genai (reversed chronological) and trajectory (native DESC) \
             inputs must answer identically"
        );
    }

    // ─── LLM input selection ────────────────────────────────────────────────

    #[test]
    fn llm_input_turns_are_chronological_most_recent_last() {
        // Newest-first rows (the order both llm handlers pass) come back
        // in prompt order: the analysis prompt labels the list "most
        // recent last", so the newest turn must be the LAST entry.
        let chronological: Vec<PreferenceEventRow> =
            (1..=5).map(|i| turn_row(i, &format!("turn {i}"))).collect();
        let mut newest_first = chronological.clone();
        newest_first.reverse();
        assert_eq!(
            llm_input_turns(newest_first.iter()),
            vec!["turn 1", "turn 2", "turn 3", "turn 4", "turn 5"]
        );
    }

    #[test]
    fn llm_input_turns_share_the_endpoint_selection_rules() {
        // Same dedupe/trim/skip rules as the turns endpoint, answered in
        // the opposite order: the scenario of
        // turns_selection_dedupes_at_the_newest_position_and_trims, with
        // the duplicate collapsing onto its newest (later) slot.
        let rows = [
            turn_row(1, "always run tests"),
            turn_row(2, "  always run tests  "),
            turn_row(3, "prefer concise replies"),
        ];
        let newest_first: Vec<PreferenceEventRow> = rows.into_iter().rev().collect();
        assert_eq!(
            llm_input_turns(newest_first.iter()),
            vec!["always run tests", "prefer concise replies"]
        );
    }

    #[test]
    fn llm_input_turns_are_identical_for_both_source_row_orders() {
        // Twin consistency at the shared level: the genai store yields
        // chronological rows (the Linux llm_findings reverses them before
        // calling) while the trajectory source yields newest-first rows
        // (the macOS llm_findings passes them through) — both must feed
        // the model the same chronological list. The macOS twin is
        // cfg-gated off Linux, so its handler cannot run there; this pins
        // the shared contract both handlers call.
        let texts = [
            "plan first",
            "write tests",
            "keep it short",
            "use rust",
            "be concise",
        ];
        let chronological: Vec<PreferenceEventRow> = texts
            .iter()
            .enumerate()
            .map(|(i, t)| turn_row(i as i64 + 1, t))
            .collect();
        let mut newest_first = chronological.clone();
        newest_first.reverse();
        assert_eq!(
            llm_input_turns(chronological.iter().rev()),
            llm_input_turns(newest_first.iter()),
            "genai (reversed chronological) and trajectory (native DESC) \
             inputs must answer identically"
        );
        assert_eq!(llm_input_turns(newest_first.iter()), texts);
    }
}
