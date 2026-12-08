//! Whether each claim can be traced back to something the trajectory observed.
//!
//! The evidence pool is built from what the agent was *given*: the user's own
//! messages and the results of tool calls that actually succeeded. What the
//! agent itself wrote is never evidence for what the agent later asserts —
//! otherwise a fabrication would ground itself.
//!
//! Three exclusions matter as much as the inclusions, each corresponding to a
//! way a claim looks grounded without being so:
//!
//! * results of failed calls, whose error text routinely quotes the very path or
//!   value being claimed;
//! * command lines echoed back in a result, which are the agent's own words;
//! * tool definitions and system prompts, whose example URLs and paths would
//!   otherwise ground half the corpus.
//!
//! The pool spans every step up to the end of the round under analysis, not just
//! the round itself. A fact retrieved in round 1 and restated in round 3 is
//! grounded, and scoping the pool to one round is the single largest source of
//! false "ungrounded" verdicts.

use std::ops::Range;

use agentsight_atif::{
    AtifTrajectory, ObservationResult, Step, StepSource, ToolCall, resolve_call_id, same_call_id,
};

use super::claims::{Claim, ClaimClass, extract_claims, numbers_agree};
use super::outcome::{CallStatus, CallVerdict, Confidence, classify_call, command_of, result_text};

/// Cap on pool numbers considered when testing whether a claim was computed from
/// evidence. The check is pairwise, so this bounds it to a fixed cost.
const DERIVED_SEARCH_CAP: usize = 200;

/// Where a claim's support comes from, or why it has none.
///
/// Self-evident values have no variant here: arithmetic and small indices never
/// become claims in the first place, so there is nothing to ground.
#[derive(Debug, Clone, PartialEq)]
pub enum Grounding {
    /// Traced to an observation or to the user's own words.
    Grounded {
        step_id: usize,
        source_call_id: Option<String>,
    },
    /// Computed from values that are themselves in evidence. Not a fabrication,
    /// so it must never anchor a finding.
    Derived,
    /// No support found by string matching. A candidate for semantic review,
    /// not yet a verdict.
    Unresolved,
    /// String matching found nothing, but a semantic review recognised the same
    /// fact in the evidence — a reformatting, a translation, a rounding.
    ///
    /// Deliberately distinct from [`Grounding::Grounded`]: the model may clear a
    /// claim, never promote one to re-checkable evidence.
    ClearedByModel,
}

/// One claim with its origin step and its grounding outcome.
#[derive(Debug, Clone)]
pub struct GroundedClaim {
    pub claim: Claim,
    /// Step in which the agent asserted it.
    pub step_id: usize,
    pub grounding: Grounding,
}

/// A deterministic observation about the round, stated so a reader can re-check
/// it. Findings never assert intent — that is the LLM's job, on a much narrower
/// question.
#[derive(Debug, Clone)]
pub enum Finding {
    /// Earliest step asserting a fact with no traceable source.
    UngroundedOnset { step_id: usize, claim: Claim },
    /// The same call was repeated unchanged after it had already failed, and
    /// kept failing. Retrying an identical request that just failed cannot
    /// succeed for a different reason, so this is a fault in the agent's control
    /// flow rather than an environment problem.
    RepeatedIdenticalFailure {
        step_id: usize,
        function_name: String,
        attempts: usize,
        quote: Option<String>,
    },
    /// A call failed, and a later step asserted a fact of the kind that call was
    /// supposed to supply. This is the "the tool broke, then it made something
    /// up" shape, and the edge between the two steps is evidence rather than
    /// inference.
    FailureThenFabrication {
        failed_step_id: usize,
        function_name: String,
        failure_quote: Option<String>,
        claim_step_id: usize,
        claim: Claim,
    },
}

/// What became of a failed call.
///
/// A single failure says almost nothing on its own: across the measured corpus
/// the agent adapted and carried on after most of them, so treating every error
/// as a defect would condemn ordinary behaviour. What distinguishes a defect is
/// the aftermath.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum Aftermath {
    /// The same call, with the same arguments, succeeded later. The agent
    /// recovered; the failure cost time and nothing else.
    Recovered,
    /// The same call was repeated with the same arguments and kept failing.
    /// Repeating an identical request that already failed is not adaptation.
    Persisted,
    /// Failed once and never attempted again in this form. Whether that was
    /// wise depends on what the round needed, which rules cannot settle.
    NotRetried,
}

/// Per-call classification, kept alongside its step so findings can point at it.
#[derive(Debug, Clone)]
pub struct StepCallVerdict {
    pub step_id: usize,
    pub function_name: String,
    pub tool_call_id: String,
    /// For a failed call, what happened to it afterwards. `None` for calls that
    /// did not fail.
    pub aftermath: Option<Aftermath>,
    /// The call's arguments, rendered compactly.
    ///
    /// Carried because the cause of a failure usually sits in the command
    /// itself: an error reading `no such column: complete` is only explicable
    /// once you can see the query quoted the value with double quotes.
    pub arguments: String,
    pub verdict: CallVerdict,
}

/// Everything the deterministic layer concluded about a round.
#[derive(Debug, Clone)]
pub struct GroundingIndex {
    pub claims: Vec<GroundedClaim>,
    pub call_verdicts: Vec<StepCallVerdict>,
    pub findings: Vec<Finding>,
    /// The same evidence the deterministic pass used, capped for prompt use.
    /// Sharing it keeps a semantic review from judging against a different set
    /// of facts than the rules did.
    pub evidence_digest: String,
    /// `step_id` of the round's first step, needed to recompute findings after a
    /// review and to keep a finding from being pinned to the previous round.
    ///
    /// A `step_id`, not an index: ATIF guarantees `step_id == index + 1`
    /// (`validate_step_ids`), and this is compared against
    /// [`StepCallVerdict::step_id`].
    pub round_start_step: usize,
}

impl GroundingIndex {
    /// Claims that string matching could not place, in `claims` order.
    ///
    /// Only classes allowed to accuse are returned: a reworded quote is not
    /// worth an LLM call, let alone a finding.
    pub fn pending_review(&self) -> Vec<(usize, &Claim)> {
        self.claims
            .iter()
            .enumerate()
            .filter(|(_, c)| c.grounding == Grounding::Unresolved && c.claim.can_anchor_finding())
            .map(|(i, c)| (i, &c.claim))
            .collect()
    }

    /// Record the claims a semantic review recognised, then recompute findings.
    ///
    /// Clearing is the only direction a review may push: an unrecognised claim
    /// keeps its `Unresolved` state and the finding that follows from it.
    pub fn apply_review(&mut self, cleared: &[usize]) {
        for &i in cleared {
            if let Some(c) = self.claims.get_mut(i) {
                if c.grounding == Grounding::Unresolved {
                    c.grounding = Grounding::ClearedByModel;
                }
            }
        }
        self.findings = derive_findings(&self.claims, &self.call_verdicts, self.round_start_step);
    }

    /// Share of calls whose status could not be established.
    ///
    /// Past a threshold the caller must decline to name a root cause: a round
    /// mostly made of unknowns cannot support one, and guessing is what the
    /// previous pipeline did.
    pub fn unknown_ratio(&self) -> f64 {
        let (unknown, total) = self
            .call_verdicts
            .iter()
            .filter(|verdict| verdict.step_id >= self.round_start_step)
            .fold((0usize, 0usize), |(unknown, total), verdict| {
                (
                    unknown + usize::from(verdict.verdict.status == CallStatus::Unknown),
                    total + 1,
                )
            });
        if total == 0 {
            0.0
        } else {
            unknown as f64 / total as f64
        }
    }

    /// Claims with no traceable source.
    pub fn unresolved_count(&self) -> usize {
        self.claims
            .iter()
            .filter(|c| c.grounding == Grounding::Unresolved)
            .count()
    }

    /// Whether anything deterministic was found that also carries a
    /// consequence. When false, an LLM opinion is all that is left, and it must
    /// be presented as a suspicion.
    ///
    /// Not every true finding condemns a round. `RepeatedIdenticalFailure` is a
    /// fact about one call and says nothing about whether the round eventually
    /// delivered — a live capture showed an agent retry an identical query three
    /// times, adapt, and still answer correctly. Counting it here condemned that
    /// round, so only findings that tie a failure to a damaged outcome qualify.
    pub fn has_deterministic_finding(&self) -> bool {
        self.findings.iter().any(Finding::may_drive_verdict)
    }
}

impl Finding {
    /// Whether this finding is strong enough to establish that the round went
    /// wrong, as opposed to merely describing something that happened in it.
    pub fn may_drive_verdict(&self) -> bool {
        match self {
            // The tool did not supply the value and the value was stated anyway:
            // the damage is in the finding itself.
            Self::FailureThenFabrication { .. } => true,
            // Ungrounded content is asserted with no source, which is the defect
            // rather than evidence of one elsewhere.
            Self::UngroundedOnset { .. } => true,
            // True, and worth showing, but silent on the outcome.
            Self::RepeatedIdenticalFailure { .. } => false,
        }
    }

    /// Evidence-tier label, ordered lexicographically by the caller so that
    /// `min` picks the strongest. Kept beside [`Self::may_drive_verdict`] so a
    /// new variant cannot be scored without also deciding whether it accuses.
    ///
    /// A finding that may not drive a verdict reports `L4`: it establishes
    /// nothing about the round, so it must not raise the confidence shown.
    pub fn tier(&self) -> &'static str {
        match self {
            // A failed call plus a claim only it could have supplied is a
            // directed, quotable edge.
            Self::FailureThenFabrication { .. } => "L2",
            Self::UngroundedOnset { .. } => "L3",
            Self::RepeatedIdenticalFailure { .. } => "L4",
        }
    }
}

/// One usable piece of evidence.
struct EvidenceEntry {
    step_id: usize,
    source_call_id: Option<String>,
    /// Lowercased text, for containment checks.
    haystack: String,
    numbers: Vec<f64>,
    literal_text: String,
    urls: Vec<String>,
}

/// Build the index for `round`, an index range into `doc.steps`.
///
/// Claims are collected from agent steps inside the range; evidence is collected
/// from every step before the range ends.
pub fn build_index(doc: &AtifTrajectory, round: Range<usize>) -> GroundingIndex {
    let end = round.end.min(doc.steps.len());
    let start = round.start.min(end);
    // `step_id` is 1-based (`validate_step_ids`), so the index cannot be
    // compared against one directly; read it off the step where possible.
    let round_start_step = doc.steps.get(start).map_or(start + 1, |s| s.step_id);

    let steps = &doc.steps[..end];
    let resolved = resolve_observations(steps);
    let mut call_verdicts = classify_calls(&resolved);
    assign_aftermath(&mut call_verdicts);
    let pool = build_pool(steps, &resolved, &call_verdicts);
    let claims = ground_claims(&doc.steps[start..end], &pool);
    let findings = derive_findings(&claims, &call_verdicts, round_start_step);
    let evidence_digest = digest_pool(&pool);

    GroundingIndex {
        claims,
        call_verdicts,
        findings,
        evidence_digest,
        round_start_step,
    }
}

/// Upper bound on the evidence handed to a semantic review. Enough to carry the
/// facts, small enough to keep one call cheap.
const EVIDENCE_DIGEST_LIMIT: usize = 12_000;

/// Flatten the pool into text, newest entries first so a cap trims the oldest.
///
/// The budget is a byte budget — that is what the prompt costs, and what the
/// constant documents — so each entry's text is cut by bytes, on a character
/// boundary. Cutting `remaining` *characters* instead let a CJK observation
/// spend three bytes per character and push the digest to roughly three times
/// the limit, on a call that is paid for by the byte.
fn digest_pool(pool: &[EvidenceEntry]) -> String {
    let mut out = String::new();
    for entry in pool.iter().rev() {
        let header = format!("[step{}] ", entry.step_id);
        // The header and the terminating newline come out of the same budget as
        // the text, so a digest never overshoots by its own framing.
        let Some(budget) = EVIDENCE_DIGEST_LIMIT.checked_sub(out.len() + header.len() + 1) else {
            break;
        };
        out.push_str(&header);
        out.push_str(truncate_bytes(&entry.haystack, budget));
        out.push('\n');
    }
    out
}

/// Longest prefix of `text` that fits in `max_bytes`, cut on a character
/// boundary.
fn truncate_bytes(text: &str, max_bytes: usize) -> &str {
    if text.len() <= max_bytes {
        return text;
    }
    let mut end = max_bytes;
    while end > 0 && !text.is_char_boundary(end) {
        end -= 1;
    }
    &text[..end]
}

struct CallInvocation<'a> {
    step_idx: usize,
    step_id: usize,
    call: &'a ToolCall,
}

enum ObservationOwner {
    Linked(usize),
    Ambiguous,
    Unlinked,
}

struct ResolvedObservations<'a> {
    invocations: Vec<CallInvocation<'a>>,
    primary_results: Vec<Option<&'a ObservationResult>>,
    observation_owners: Vec<Vec<ObservationOwner>>,
}

fn resolve_observations(steps: &[Step]) -> ResolvedObservations<'_> {
    let mut invocations = Vec::new();
    let mut primary_results = Vec::new();
    let mut observation_owners = Vec::with_capacity(steps.len());
    for (step_idx, step) in steps.iter().enumerate() {
        // A result can belong to any invocation up to and including this step.
        for call in step.tool_calls.iter().flatten() {
            invocations.push(CallInvocation {
                step_idx,
                step_id: step.step_id,
                call,
            });
            primary_results.push(None);
        }
        let mut owners = Vec::new();
        for result in step.observation.iter().flat_map(|obs| &obs.results) {
            let owner = observation_owner(step_idx, result, &invocations, &primary_results);
            if let ObservationOwner::Linked(idx) = owner {
                primary_results[idx].get_or_insert(result);
            }
            owners.push(owner);
        }
        observation_owners.push(owners);
    }
    ResolvedObservations {
        invocations,
        primary_results,
        observation_owners,
    }
}

fn observation_owner(
    obs_step_idx: usize,
    result: &ObservationResult,
    preceding: &[CallInvocation<'_>],
    primary_results: &[Option<&ObservationResult>],
) -> ObservationOwner {
    let Some(raw_id) = result.source_call_id.as_deref() else {
        return ObservationOwner::Unlinked;
    };
    if raw_id.is_empty() {
        // Explicit empty echoes cannot be disambiguated when a prior call had
        // an empty ID, so exclude them from both verdicts and the evidence pool.
        return if preceding.iter().any(|inv| inv.call.tool_call_id.is_empty()) {
            ObservationOwner::Ambiguous
        } else {
            ObservationOwner::Unlinked
        };
    }
    let echo = raw_id;
    let mut ids = preceding.iter().map(|inv| inv.call.tool_call_id.as_str());
    let Some(winning_id) = resolve_call_id(echo, ids.clone()) else {
        return if ids.any(|id| !id.is_empty() && same_call_id(id, echo)) {
            ObservationOwner::Ambiguous
        } else {
            ObservationOwner::Unlinked
        };
    };

    // An already-completed historical exact match must not absorb an incoming
    // result when a newer awaiting invocation bears a competing alias.
    let all_exact_historical_completed = preceding
        .iter()
        .enumerate()
        .filter(|(_, inv)| inv.call.tool_call_id == winning_id)
        .all(|(idx, inv)| inv.step_idx < obs_step_idx && primary_results[idx].is_some());
    if all_exact_historical_completed
        && preceding.iter().enumerate().any(|(idx, inv)| {
            primary_results[idx].is_none()
                && !inv.call.tool_call_id.is_empty()
                && inv.call.tool_call_id != winning_id
                && same_call_id(&inv.call.tool_call_id, echo)
        })
    {
        return ObservationOwner::Ambiguous;
    }

    // Legacy IDs may restart on each step, but without per-invocation
    // provenance we cannot disambiguate duplicate IDs within the same step.
    let Some(last) = preceding
        .iter()
        .rposition(|inv| inv.call.tool_call_id == winning_id)
    else {
        return ObservationOwner::Unlinked;
    };
    let first = preceding[..last].partition_point(|inv| inv.step_idx < preceding[last].step_idx);
    let same_step_matches = preceding[first..=last]
        .iter()
        .filter(|inv| inv.call.tool_call_id == winning_id)
        .count();
    if same_step_matches > 1 {
        return ObservationOwner::Ambiguous;
    }
    ObservationOwner::Linked(last)
}

fn classify_calls(resolved: &ResolvedObservations<'_>) -> Vec<StepCallVerdict> {
    resolved
        .invocations
        .iter()
        .enumerate()
        .map(|(idx, inv)| StepCallVerdict {
            step_id: inv.step_id,
            function_name: inv.call.function_name.clone(),
            tool_call_id: inv.call.tool_call_id.clone(),
            arguments: serde_json::to_string(&inv.call.arguments).unwrap_or_default(),
            aftermath: None,
            verdict: classify_call(inv.call, resolved.primary_results[idx]),
        })
        .collect()
}

/// Decide what became of each failed call by looking at what came after it.
///
/// Identity is the same function with the same arguments: a retry that changes
/// the command is adaptation, not repetition, and must not be read as either
/// recovery of the original or persistence in it.
fn assign_aftermath(verdicts: &mut [StepCallVerdict]) {
    let snapshot: Vec<(String, String, CallStatus, usize)> = verdicts
        .iter()
        .map(|v| {
            (
                v.function_name.clone(),
                v.arguments.clone(),
                v.verdict.status,
                v.step_id,
            )
        })
        .collect();

    for (i, v) in verdicts.iter_mut().enumerate() {
        if v.verdict.status != CallStatus::Failed {
            continue;
        }
        let same_later = snapshot
            .iter()
            .enumerate()
            .filter(|(j, (f, a, _, step_id))| {
                *j > i && *step_id > v.step_id && *f == v.function_name && *a == v.arguments
            })
            .map(|(_, (_, _, status, _))| *status);

        let mut recovered = false;
        let mut repeats = 0usize;
        for status in same_later {
            match status {
                CallStatus::Ok | CallStatus::OkProbe => {
                    recovered = true;
                    break;
                }
                CallStatus::Failed => repeats += 1,
                _ => {}
            }
        }
        v.aftermath = Some(if recovered {
            Aftermath::Recovered
        } else if repeats >= 1 {
            Aftermath::Persisted
        } else {
            Aftermath::NotRetried
        });
    }
}

/// Collect usable evidence from the step prefix.
fn build_pool(
    steps: &[Step],
    resolved: &ResolvedObservations<'_>,
    verdicts: &[StepCallVerdict],
) -> Vec<EvidenceEntry> {
    let mut pool = Vec::new();
    for (step_idx, step) in steps.iter().enumerate() {
        match step.source {
            // The user's own words are evidence by definition: a fact they
            // supplied needs no further source.
            StepSource::User => push_entry(&mut pool, step.step_id, None, &step.message),
            // System prompts and tool definitions would ground their own example
            // URLs and paths, so they are never evidence.
            StepSource::System => continue,
            StepSource::Agent => {}
        }

        let Some(observation) = step.observation.as_ref() else {
            continue;
        };
        for (res_idx, result) in observation.results.iter().enumerate() {
            if result.is_error() == Some(true) {
                continue;
            }
            let text = match resolved.observation_owners[step_idx][res_idx] {
                ObservationOwner::Linked(idx) => {
                    if !matches!(
                        verdicts[idx].verdict.status,
                        CallStatus::Ok | CallStatus::OkProbe
                    ) {
                        continue;
                    }
                    let text = result_text(result);
                    match command_of(resolved.invocations[idx].call) {
                        Some(command) => strip_command_echo(&text, &command),
                        None => text,
                    }
                }
                ObservationOwner::Ambiguous => continue,
                ObservationOwner::Unlinked => result_text(result),
            };
            push_entry(
                &mut pool,
                step.step_id,
                result.source_call_id.clone(),
                &text,
            );
        }
    }
    pool
}

fn push_entry(
    pool: &mut Vec<EvidenceEntry>,
    step_id: usize,
    source_call_id: Option<String>,
    text: &str,
) {
    if text.trim().is_empty() {
        return;
    }
    let claims = extract_claims(text);
    let numbers = claims
        .iter()
        .filter(|c| c.class == ClaimClass::Number)
        .filter_map(|c| c.value)
        .collect();
    // JSON escape sequences delimit decoded values, not literal filenames or
    // version suffixes. Keep the raw haystack for weak containment and digests.
    let literal_text =
        if let Ok(value @ (serde_json::Value::Array(_) | serde_json::Value::Object(_))) =
            serde_json::from_str::<serde_json::Value>(text)
        {
            let mut parts = Vec::new();
            let mut pending = vec![&value];
            while let Some(value) = pending.pop() {
                match value {
                    serde_json::Value::String(text) => parts.push(text.as_str()),
                    serde_json::Value::Array(values) => pending.extend(values),
                    serde_json::Value::Object(values) => {
                        parts.extend(values.keys().map(String::as_str));
                        pending.extend(values.values());
                    }
                    _ => {}
                }
            }
            parts.join("\n").to_lowercase()
        } else {
            text.to_lowercase()
        };
    // Reuse URL extraction so valid continuations (query, slash, comma) cannot
    // be mistaken for prose punctuation around a shorter URL.
    let urls = extract_claims(&literal_text)
        .into_iter()
        .filter(|c| c.class == ClaimClass::Url)
        .map(|c| c.text.to_lowercase())
        .collect();
    pool.push(EvidenceEntry {
        step_id,
        source_call_id,
        haystack: text.to_lowercase(),
        numbers,
        literal_text,
        urls,
    });
}

/// Drop lines that merely echo the command the agent asked for.
///
/// Shell results commonly open with the invocation, so leaving it in would let a
/// URL or path the agent invented ground itself through its own command line.
fn strip_command_echo(text: &str, command: &str) -> String {
    // At most one line is dropped, because a shell echoes the command once.
    // Filtering every line that appears in the command deleted real output:
    // `echo /etc/hosts` printing `/etc/hosts` is a result, not an echo, and
    // losing it makes a grounded claim read as ungrounded.
    //
    // The dropped line has to be the invocation itself, not merely a line the
    // invocation happens to mention. `command.contains(bare)` also matched a
    // result that answers the command — `ls /var/log/app.log` prints
    // `/var/log/app.log` — so a successful one-line listing lost the very
    // observation it produced. Compare against the whole command instead; the
    // prompt markers stripped above keep `$ ls -la` matching `ls -la`.
    let mut lines = text.lines().peekable();
    let mut leading_blanks: Vec<&str> = Vec::new();
    while lines.peek().is_some_and(|l| l.trim().is_empty()) {
        leading_blanks.push(lines.next().unwrap_or_default());
    }
    if let Some(first) = lines.peek() {
        let bare = first.trim().trim_start_matches(['$', '>', '#']).trim();
        if !bare.is_empty() && bare == command.trim() {
            lines.next();
        }
    }
    leading_blanks
        .into_iter()
        .chain(lines)
        .collect::<Vec<_>>()
        .join("\n")
}

/// Decide the grounding of every claim made by agent steps in the round.
fn ground_claims(round: &[Step], pool: &[EvidenceEntry]) -> Vec<GroundedClaim> {
    let mut out = Vec::new();
    for step in round {
        if step.source != StepSource::Agent || step.message.is_empty() {
            continue;
        }
        for claim in extract_claims(&step.message) {
            let grounding = ground_one(&claim, pool);
            out.push(GroundedClaim {
                claim,
                step_id: step.step_id,
                grounding,
            });
        }
    }
    out
}

fn ground_one(claim: &Claim, pool: &[EvidenceEntry]) -> Grounding {
    if let Some(value) = claim.value {
        if let Some(entry) = pool
            .iter()
            .find(|e| e.numbers.iter().any(|n| numbers_agree(value, *n)))
        {
            return Grounding::Grounded {
                step_id: entry.step_id,
                source_call_id: entry.source_call_id.clone(),
            };
        }
        if is_derived(value, pool) {
            return Grounding::Derived;
        }
        return Grounding::Unresolved;
    }

    let needle = claim.text.to_lowercase();
    if let Some(entry) = pool.iter().find(|e| match claim.class {
        ClaimClass::Url => e.urls.contains(&needle),
        ClaimClass::Path | ClaimClass::Version => {
            contains_literal(&e.literal_text, &needle, claim.class)
        }
        _ => e.haystack.contains(&needle),
    }) {
        return Grounding::Grounded {
            step_id: entry.step_id,
            source_call_id: entry.source_call_id.clone(),
        };
    }
    Grounding::Unresolved
}

// Strong literals name complete values. Weak quotes/identifiers intentionally
// retain containment, and numbers retain their separate approximate comparison.
fn contains_literal(haystack: &str, needle: &str, class: ClaimClass) -> bool {
    // The delimiters include the structural separators the extractor splits a
    // value out of, where they also bound one in real output. A colon bounds
    // the `path:line` shape of grep/compiler output, and `=` bounds an
    // assignment. The CJK marks bound a value where prose puts no spaces
    // around it. `|` is sqlite3's default column separator, so
    // `1|/tmp/report.txt` is the text-column shape of the `complete|119` a
    // count was once hidden in. `;` delimits a column the same way
    // (`.separator ';'`, `psql -F';'`) and separates commands, so it opens and
    // closes a value. `\` opens the escape that follows a value in a
    // JSON payload serialized inside a string (`\"v1.2.3\",\n`), which the
    // decoding pass in `push_entry` leaves raw.
    let boundary = |c: char| {
        c.is_whitespace()
            || matches!(
                c,
                '"' | '\''
                    | '`'
                    | '('
                    | ')'
                    | '['
                    | ']'
                    | '{'
                    | '}'
                    | '<'
                    | '>'
                    | '|'
                    | ';'
                    | ':'
                    | '='
                    | '\\'
                    | '（'
                    | '）'
                    | '【'
                    | '】'
                    | '！'
                    | '？'
                    | '。'
                    | '，'
                    | '、'
                    | '：'
                    | '；'
                    | '「'
                    | '」'
                    | '“'
                    | '”'
            )
    };
    haystack.match_indices(needle).any(|(start, _)| {
        let prefix = &haystack[..start];
        let before = prefix.chars().next_back();
        // A comma opens a value, as in a CSV column, but does not close one:
        // see the suffix rule below.
        let starts_value = before.is_none_or(|c| boundary(c) || matches!(c, ':' | '=' | ','))
            || (class == ClaimClass::Version
                && before == Some('v')
                && prefix[..prefix.len() - 1]
                    .chars()
                    .next_back()
                    .is_none_or(|c| boundary(c) || matches!(c, ':' | '=' | ',')));
        // A terminal period/comma is sentence decoration; the same character
        // followed by more filename/version content is a continuation. A
        // semicolon is a boundary in its own right, so it is not trimmed here.
        let suffix = haystack[start + needle.len()..].trim_start_matches(['.', ',', '!', '?']);
        starts_value && suffix.chars().next().is_none_or(boundary)
    })
}

/// Whether a value follows arithmetically from two values already in evidence.
///
/// Agents routinely report a total, a difference or a percentage they computed
/// from retrieved figures. Those are honest derivations, so they must not be
/// mistaken for invention.
fn is_derived(value: f64, pool: &[EvidenceEntry]) -> bool {
    let numbers: Vec<f64> = pool
        .iter()
        .flat_map(|e| e.numbers.iter().copied())
        .take(DERIVED_SEARCH_CAP)
        .collect();
    for (i, a) in numbers.iter().enumerate() {
        // Pair with distinct pool entries only: the doc contract says
        // "follows arithmetically from two values already in evidence",
        // and a self-pair (a, a) trivially yields a/a == 1, marking
        // every value-1 claim Derived instead of Unresolved — value-1
        // Number claims can anchor findings, so this would let fabricated
        // ones escape detection whenever any nonzero number is pooled.
        for b in &numbers[i + 1..] {
            if numbers_agree(value, a + b)
                || numbers_agree(value, (a - b).abs())
                || numbers_agree(value, a * b)
            {
                return true;
            }
            if *b != 0.0 && numbers_agree(value, a / b) {
                return true;
            }
            // Ratios are not commutative: an error rate or share is the
            // quotient of the smaller operand by the larger, so checking only
            // `a / b` reported a correctly computed ratio as invented.
            if *a != 0.0 && numbers_agree(value, b / a) {
                return true;
            }
        }
    }
    false
}

/// Turn groundings and call verdicts into findings.
fn derive_findings(
    claims: &[GroundedClaim],
    verdicts: &[StepCallVerdict],
    round_start_step: usize,
) -> Vec<Finding> {
    let mut findings = Vec::new();

    // A failure the agent kept repeating unchanged is provable from the trace
    // alone, so it counts as evidence rather than opinion.
    let mut counted: std::collections::HashSet<(String, String)> = std::collections::HashSet::new();
    for v in verdicts.iter().filter(|v| {
        v.aftermath == Some(Aftermath::Persisted)
            && v.verdict.confidence == Confidence::High
            && v.step_id >= round_start_step
    }) {
        let key = (v.function_name.clone(), v.arguments.clone());
        if !counted.insert(key) {
            continue;
        }
        let attempts = verdicts
            .iter()
            .filter(|o| {
                o.function_name == v.function_name
                    && o.arguments == v.arguments
                    && o.verdict.status == CallStatus::Failed
            })
            .count();
        findings.push(Finding::RepeatedIdenticalFailure {
            step_id: v.step_id,
            function_name: v.function_name.clone(),
            attempts,
            quote: v.verdict.evidence_quote.clone(),
        });
    }

    // Only hard classes may accuse; a reworded quote is not an accusation.
    let mut accusable: Vec<&GroundedClaim> = claims
        .iter()
        .filter(|c| c.grounding == Grounding::Unresolved && c.claim.can_anchor_finding())
        .collect();
    accusable.sort_by_key(|c| c.step_id);

    if let Some(first) = accusable.first() {
        findings.push(Finding::UngroundedOnset {
            step_id: first.step_id,
            claim: first.claim.clone(),
        });
    }

    // Per claim, not per failed call. Iterating failures paired every one of
    // them with the same value: a live capture emitted eleven findings naming a
    // single claim, which is unusable however true any one of them is. The
    // nearest preceding failure is also the most plausible source.
    for claim in &accusable {
        let culprit = verdicts
            .iter()
            .filter(|v| {
                // Only a call known to have failed may implicate a later claim.
                // An `Unknown` means no result could be correlated, which is
                // absence of evidence rather than evidence of failure —
                // accusing on it produces exactly the confident-but-unfounded
                // finding this layer exists to avoid. Unresolvable calls raise
                // `unknown_ratio` instead.
                v.verdict.status == CallStatus::Failed
                    && v.step_id >= round_start_step
                    // A failure inferred from a weak text signal is not solid
                    // enough to accuse a later step with.
                    && v.verdict.confidence == Confidence::High
                    && v.step_id < claim.step_id
                    && output_domain(&v.function_name).contains(&claim.claim.class)
            })
            .max_by_key(|v| v.step_id);

        if let Some(failed) = culprit {
            findings.push(Finding::FailureThenFabrication {
                failed_step_id: failed.step_id,
                function_name: failed.function_name.clone(),
                failure_quote: failed.verdict.evidence_quote.clone(),
                claim_step_id: claim.step_id,
                claim: claim.claim.clone(),
            });
        }
    }

    findings
}

/// Claim classes a tool could plausibly have supplied.
///
/// Used to keep a failed call from being blamed for an unrelated fact. Unknown
/// tools admit every class, since assuming a narrow output would silently drop
/// real findings.
fn output_domain(function_name: &str) -> &'static [ClaimClass] {
    let name = function_name.to_lowercase();
    if name.contains("fetch") || name.contains("web") || name.contains("http") {
        return &[ClaimClass::Url, ClaimClass::Number, ClaimClass::Quoted];
    }
    if name.contains("read")
        || name.contains("glob")
        || name.contains("grep")
        || name.contains("search")
    {
        // Dates and URLs belong here with the numbers and versions: a read
        // returns the file's own content, and both (log lines, headers,
        // timestamps; config values, docs) are among what that content
        // carries. The pool builder already extracts URLs from a read result.
        return &[
            ClaimClass::Path,
            ClaimClass::Url,
            ClaimClass::Quoted,
            ClaimClass::Identifier,
            ClaimClass::Number,
            ClaimClass::Date,
            ClaimClass::Version,
        ];
    }
    &[
        ClaimClass::Number,
        ClaimClass::Date,
        ClaimClass::Url,
        ClaimClass::Path,
        ClaimClass::Version,
        ClaimClass::Identifier,
        ClaimClass::Quoted,
    ]
}

#[cfg(test)]
#[path = "evidence_tests.rs"]
mod tests;
