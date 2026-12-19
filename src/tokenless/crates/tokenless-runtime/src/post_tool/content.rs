//! Bounded content detection for PostTool domain dispatch.
//!
//! Detection is a pure function of the content with bounded work. Most
//! detectors inspect only the first [`MAX_SCAN_BYTES`] bytes / [`MAX_SCAN_LINES`]
//! lines; JSON and build-log detection also sample bounded trailing content.
//! Path-list detection validates every complete record in the byte-bounded
//! prefix, while VCS status and VCS log detection validate their complete
//! grammars in a single streaming pass up to a bounded 1 MiB ceiling
//! (returning `false` above that cap so partial matches never preempt
//! downstream domains).
//! Full-input parsing belongs inside the selected compressor. When no cheap signal
//! is decisive the detector prefers the more general class, and ultimately
//! [`ContentType::PlainText`] or [`ContentType::Unknown`]; the Runtime routes
//! unsupported domains to passthrough until their compressor is deliberately
//! connected.

mod browser_snapshot;
mod build_log;
mod diff;
mod html;
mod json;
mod search_results;
mod source_code;
mod stack_trace;
mod tabular;
mod vcs_log;
mod vcs_status;

use tokenless_compressors::SearchResultsCompressor;
use tokenless_protocol::ContentType;

/// Detection inspects at most this many leading bytes.
pub const MAX_SCAN_BYTES: usize = 64 * 1024;
/// Detection inspects at most this many leading lines.
pub const MAX_SCAN_LINES: usize = 200;

/// Classifies content into the taxonomy. Deterministic: identical input
/// always produces the identical class.
///
/// Checks run from the most distinctive shape to the most general one, so a
/// build log that merely *contains* a traceback stays [`ContentType::BuildLog`]
/// while content that *starts as* a traceback is [`ContentType::StackTrace`].
#[must_use]
pub fn detect(content: &str) -> ContentType {
    classify(content, true)
}

/// Classifies content with the JSON bracket sniff switched off.
///
/// [`ContentType::Json`] rests on a bracket sniff that the JSON domain then
/// confirms by parsing. When that parse rejects the content — an NDJSON
/// stream or two concatenated documents — the caller re-classifies with this
/// so the reported domain describes the text that was actually handled.
/// Every other check is identical to [`detect`].
#[must_use]
pub fn detect_excluding_json(content: &str) -> ContentType {
    classify(content, false)
}

fn classify(content: &str, json_sniff: bool) -> ContentType {
    // One leading byte-order mark is format, not content, for every domain's
    // reader — the HTML tokenizer ignores it, JSON parsers skip it, and a
    // spreadsheet exports its CSV with one. `trim_start` cannot strip it
    // (U+FEFF is a format character, not whitespace), so a marked document
    // kept the mark in front of every head-anchored signal and fell through
    // to plain text in every domain except HTML, whose detector had learned
    // to skip the mark itself. Strip it once here, for all of them; a second
    // mark is content and stays.
    let content = content.strip_prefix('\u{feff}').unwrap_or(content);
    let scan = scan_prefix(content);
    if scan.trim().is_empty() {
        return ContentType::Unknown;
    }
    if !mostly_text(scan) {
        return ContentType::Unknown;
    }
    // Snapshots can embed diff/test/source markers that later detectors would
    // claim; their ref/uid anchors are the most distinctive shape, so they run
    // first. Real diffs keep ownership via the detector's diff guard.
    if browser_snapshot::is_browser_snapshot(scan, scan.len() < content.len()) {
        return ContentType::BrowserSnapshot;
    }
    if diff::is_diff(scan) {
        return ContentType::Diff;
    }
    if vcs_status::is_vcs_status(content) {
        return ContentType::VcsStatus;
    }
    if vcs_log::is_vcs_log(content) {
        return ContentType::VcsLog;
    }
    if stack_trace::is_stack_trace(scan) {
        return ContentType::StackTrace;
    }
    // Bracket sniff on the content's head and bounded tail: the JSON
    // compressor is the authority — it parses, and non-record JSON passes
    // through there.
    if json_sniff && json::is_json_like(content) {
        return ContentType::Json;
    }
    if html::is_html_document(scan) {
        return ContentType::Html;
    }
    if search_results::is_search_results(scan) {
        return ContentType::SearchResults;
    }
    if build_log::is_build_log(content) {
        return ContentType::BuildLog;
    }
    if source_code::is_source_code(scan) {
        return ContentType::SourceCode;
    }
    if tabular::is_tabular(content) {
        return ContentType::Tabular;
    }
    // Retain established source/table routes when slash-bearing rows
    // could also be interpreted as paths.
    // Validate the entire byte sample so a bad record after line 200 cannot
    // be hidden by the general line-based detection budget.
    let path_scan = if scan.len() < content.len() {
        // A byte-limited fragment can end inside a path or between CR and LF.
        // Only complete received records are evidence for this strict detector.
        scan.rfind('\n').map_or("", |end| &scan[..=end])
    } else {
        scan
    };
    if SearchResultsCompressor.is_path_list(path_scan) {
        return ContentType::SearchResults;
    }
    ContentType::PlainText
}

/// The bounded slice all line-based checks operate on, cut at a char
/// boundary at most [`MAX_SCAN_BYTES`] into the content.
pub(crate) fn scan_prefix(content: &str) -> &str {
    if content.len() <= MAX_SCAN_BYTES {
        return content;
    }
    let mut end = MAX_SCAN_BYTES;
    while !content.is_char_boundary(end) {
        end -= 1;
    }
    &content[..end]
}

fn scan_lines(scan: &str) -> impl Iterator<Item = &str> {
    scan.lines().take(MAX_SCAN_LINES)
}

fn non_empty_lines(scan: &str) -> impl Iterator<Item = &str> {
    scan_lines(scan).filter(|l| !l.trim().is_empty())
}

/// Rejects binary-like input: more than 5% of the leading bytes are control
/// characters other than the whitespace family and ESC (ANSI sequences are
/// legitimate in terminal output).
fn mostly_text(scan: &str) -> bool {
    let sample = &scan.as_bytes()[..scan.len().min(4096)];
    let control = sample
        .iter()
        .filter(|b| b.is_ascii_control() && !matches!(b, b'\n' | b'\r' | b'\t' | 0x1b))
        .count();
    control * 20 <= sample.len()
}

#[cfg(test)]
mod tests;
