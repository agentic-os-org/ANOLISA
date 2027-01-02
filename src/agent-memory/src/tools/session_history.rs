//! Session history tools — query past sessions and their tool call logs.
//!
//! Tools:
//! - `memory_sessions`: list historical session summaries from facts/summary/
//! - `memory_timeline`: show tool call log from a specific session

use std::borrow::Cow;
use std::cmp::Ordering;
use std::collections::{BinaryHeap, VecDeque};
use std::io::{BufRead, BufReader, Read};
use std::os::fd::AsFd;
use std::path::{Path, PathBuf};

use chrono::{DateTime, Utc};
use serde::Serialize;

use super::memory_timestamp::{compare_created_at_descending, parse_created_at};
use crate::audit::AuditEntry;
use crate::error::{MemoryError, Result};
use crate::safe_fs;
use crate::service::MemoryService;

/// Summary of a historical session.
#[derive(Debug, Serialize)]
pub struct SessionSummary {
    /// Session ID.
    pub session_id: String,
    /// When the session summary was created.
    pub created_at: String,
    /// Number of tool calls in the session.
    pub tool_calls: usize,
    /// Tools used (unique names).
    pub tools_used: Vec<String>,
    /// Files modified during the session.
    pub files_modified: Vec<String>,
    /// Brief description (from summary fact content).
    pub description: String,
}

/// A single tool call entry in a session timeline.
#[derive(Debug, Clone, Serialize)]
pub struct TimelineEntry {
    pub timestamp: String,
    pub tool: String,
    pub path: String,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bytes: Option<u64>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

// Display order puts the worst retained session at the top of the max-heap.
struct RankedSession {
    time: Option<DateTime<Utc>>,
    path: PathBuf,
    summary: SessionSummary,
}

impl RankedSession {
    fn compare_key(
        &self,
        time: &Option<DateTime<Utc>>,
        created_at: &str,
        session_id: &str,
        path: &Path,
    ) -> Ordering {
        compare_created_at_descending(
            (
                &self.time,
                &self.summary.created_at,
                &self.summary.session_id,
            ),
            (time, created_at, session_id),
        )
        .then_with(|| self.path.as_path().cmp(path))
    }
}

impl Ord for RankedSession {
    fn cmp(&self, other: &Self) -> Ordering {
        self.compare_key(
            &other.time,
            &other.summary.created_at,
            &other.summary.session_id,
            &other.path,
        )
    }
}

impl PartialOrd for RankedSession {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl PartialEq for RankedSession {
    fn eq(&self, other: &Self) -> bool {
        self.cmp(other) == Ordering::Equal
    }
}

impl Eq for RankedSession {}

/// List historical session summaries from `facts/summary/` directory.
pub fn memory_sessions(svc: &MemoryService, limit: usize) -> Result<String> {
    const EMPTY: &str = "(no historical sessions found)";
    let summary_rel = Path::new("facts").join("summary");
    match safe_fs::metadata(svc.mount.root_fd.as_fd(), &summary_rel) {
        Ok(_) => {}
        Err(MemoryError::NotFound(_)) => return Ok(EMPTY.to_string()),
        Err(e) => return Err(e),
    }

    let summary_dir = svc.mount.root.join(&summary_rel);
    // Opening the directory can still fail, even when no summaries are requested.
    let entries = std::fs::read_dir(&summary_dir)?;
    if limit == 0 {
        return Ok(EMPTY.to_string());
    }

    let mut sessions = BinaryHeap::<RankedSession>::new();
    let mut content = Vec::with_capacity(SUMMARY_PREFIX_BYTES);
    for entry in entries {
        let entry = match entry {
            Ok(e) => e,
            Err(_) => continue,
        };
        let path = entry.path();
        if path.extension().and_then(|e| e.to_str()) != Some("md") {
            continue;
        }
        if !entry.file_type().is_ok_and(|ft| ft.is_file()) {
            continue;
        }
        let entry_rel = summary_rel.join(entry.file_name());
        let Ok(file) = safe_fs::open_read(svc.mount.root_fd.as_fd(), &entry_rel) else {
            continue;
        };
        if !file.metadata().is_ok_and(|m| m.is_file()) {
            continue;
        }
        let cutoff = if sessions.len() == limit {
            sessions.peek()
        } else {
            None
        };
        let Ok(Some(session)) = read_session(file, path, cutoff, &mut content) else {
            continue;
        };
        if cutoff.is_some() {
            sessions.pop();
        }
        sessions.push(session);
    }

    if sessions.is_empty() {
        return Ok(EMPTY.to_string());
    }
    let sessions: Vec<_> = sessions
        .into_sorted_vec()
        .into_iter()
        .map(|item| item.summary)
        .collect();

    svc.audit_log(
        AuditEntry::new("memory_sessions")
            .path(format!("{} sessions", sessions.len()))
            .bytes(0),
    );

    serde_json::to_string_pretty(&sessions)
        .map_err(|e| MemoryError::Other(format!("serialize: {e}")))
}

/// Show the tool call timeline for a specific session.
/// Reads from `.anolisa/session-logs/<session_id>.jsonl`.
pub fn memory_timeline(svc: &MemoryService, session_id: &str, limit: usize) -> Result<String> {
    // Validate session_id to prevent path traversal (e.g. "../../etc/passwd").
    if session_id.is_empty()
        || session_id.contains('/')
        || session_id.contains('\\')
        || session_id.contains("..")
        || session_id.contains('\0')
    {
        return Err(MemoryError::InvalidArgument(format!(
            "invalid session_id: {session_id:?}"
        )));
    }

    let log_rel = Path::new(svc.mount.meta_dir_name())
        .join("session-logs")
        .join(format!("{session_id}.jsonl"));
    let file = safe_fs::open_read(svc.mount.root_fd.as_fd(), &log_rel).map_err(|e| match e {
        MemoryError::NotFound(_) => {
            MemoryError::NotFound(format!("session log for '{session_id}' not found"))
        }
        other => other,
    })?;
    if !file.metadata()?.is_file() {
        return Err(MemoryError::InvalidArgument(format!(
            "session log for '{session_id}' is not a regular file"
        )));
    }

    let mut reader = BufReader::new(file);
    let mut line = String::new();
    let mut entries = VecDeque::new();
    let mut total: u64 = 0;

    // Count every valid line, but retain only the tail in file order.
    while reader.read_line(&mut line)? != 0 {
        if let Ok(entry) = serde_json::from_str::<serde_json::Value>(&line) {
            total += 1;
            if limit != 0 {
                if entries.len() == limit {
                    entries.pop_front();
                }
                entries.push_back(TimelineEntry {
                    timestamp: entry["ts"].as_str().unwrap_or("").to_string(),
                    tool: entry["tool"].as_str().unwrap_or("").to_string(),
                    path: entry["path"].as_str().unwrap_or("").to_string(),
                    ok: entry["ok"].as_bool().unwrap_or(false),
                    bytes: entry["bytes"].as_u64(),
                    error: entry["error"].as_str().map(|s| s.to_string()),
                });
            }
        }
        line.clear();
    }

    svc.audit_log(
        AuditEntry::new("memory_timeline")
            .path(session_id.to_string())
            .bytes(entries.len() as u64),
    );

    let mut out = format!(
        "Timeline for session {session_id} ({total} total entries, showing {}):\n\n",
        entries.len()
    );
    for entry in &entries {
        let status = if entry.ok { "✓" } else { "✗" };
        out.push_str(&format!(
            "[{}] {} {} {}\n",
            entry.timestamp, status, entry.tool, entry.path
        ));
        if let Some(ref err) = entry.error {
            out.push_str(&format!("       error: {err}\n"));
        }
    }

    Ok(out)
}

// ── Helpers ─────────────────────────────────────────────────────

// Enough for a typical generated summary header. Longer headers fall back
// to the full reader so the buffer size never limits the metadata.
const SUMMARY_PREFIX_BYTES: usize = 256;

fn read_session(
    mut reader: impl Read,
    path: PathBuf,
    cutoff: Option<&RankedSession>,
    content: &mut Vec<u8>,
) -> std::io::Result<Option<RankedSession>> {
    content.clear();
    let prefix = if cutoff.is_some() {
        reader
            .by_ref()
            .take(SUMMARY_PREFIX_BYTES as u64)
            .read_to_end(content)?;
        buffered_session_fields(content)
    } else {
        None
    };
    let needs_body = prefix.is_some();
    let (session_id, created_at) = match prefix {
        Some(fields) => fields,
        None => {
            // A later duplicate key can change the rank.
            reader.read_to_end(content)?;
            buffered_session_fields(content).unwrap_or_default()
        }
    };
    let session_id = session_id
        .map(Cow::Borrowed)
        .unwrap_or_else(|| path.file_stem().unwrap_or_default().to_string_lossy());
    let time = parse_created_at(created_at);
    if cutoff.is_some_and(|last| {
        last.compare_key(&time, created_at, &session_id, &path)
            .is_le()
    }) {
        return Ok(None);
    }

    let session_id = session_id.into_owned();
    let created_at = created_at.to_owned();
    if needs_body {
        reader.read_to_end(content)?;
    }
    // A corrupt tail must not displace a valid session in the heap.
    let content = std::str::from_utf8(content)
        .map_err(|err| std::io::Error::new(std::io::ErrorKind::InvalidData, err))?;
    let body = extract_body(content);
    Ok(Some(RankedSession {
        time,
        summary: SessionSummary {
            session_id,
            created_at,
            tool_calls: parse_count_from_body(body),
            tools_used: parse_list_from_body(body, "tools:"),
            files_modified: parse_list_from_body(body, "files:"),
            description: body.chars().take(200).collect(),
        },
        path,
    }))
}

// A buffered read may stop in the middle of a UTF-8 body character.
fn buffered_session_fields(bytes: &[u8]) -> Option<(Option<&str>, &str)> {
    let prefix = match std::str::from_utf8(bytes) {
        Ok(text) => text,
        Err(err) => std::str::from_utf8(&bytes[..err.valid_up_to()]).ok()?,
    };
    session_fields(prefix)
}

fn session_fields(content: &str) -> Option<(Option<&str>, &str)> {
    let (header, _) = content.strip_prefix("---\n")?.split_once("\n---")?;
    let mut session_id = None;
    let mut created_at = "";
    for line in header.lines() {
        let Some((key, value)) = line.split_once(": ") else {
            continue;
        };
        let value = value.trim().trim_matches('"');
        match key.trim() {
            "session_id" => session_id = Some(value),
            "created_at" => created_at = value,
            _ => {}
        }
    }
    Some((session_id, created_at))
}

fn extract_body(content: &str) -> &str {
    // Same fence rule as the canonical key reader, so a file that ends at its
    // closing fence yields an empty body instead of the raw fence block
    // (GH-3580).
    match super::frontmatter::split(content) {
        Some((_, body)) => body.trim(),
        None => content.trim(),
    }
}

/// Ordered most-specific first; the first needle present in a line wins.
const COUNT_NEEDLES: &[&str] = &["次工具调用", "tool calls", "工具调用", "tool call", "调用"];

/// Clause delimiters for the count scans: the number quantifying the
/// keyword has to sit in the keyword's own clause, so a duration in the
/// previous one ("耗时 15 分钟，调用 mem_read", "耗时 15 分钟: 工具调用 42
/// 次") cannot be picked up. The ASCII colon joins the set because it is
/// the common separator before a count in mixed-language bodies.
const CLAUSE_DELIMS: [char; 15] = [
    '，', '。', '；', '！', '？', '、', '：', ',', ';', '.', '!', '?', ':', '（', '）',
];

/// Whether the `CLAUSE_DELIMS` candidate at byte `i` of `s` really
/// separates clauses: a ',' or '.' with ASCII digits on both sides joins
/// a number ("1,234") rather than splitting it — cutting there would
/// hand the scans the "234" fragment, which parses as a count. Sentence
/// punctuation keeps a non-digit on one side and still cuts.
fn delim_cuts(s: &str, i: usize) -> bool {
    let sep = s[i..]
        .chars()
        .next()
        .expect("delimiter position is char-aligned");
    if sep == ',' || sep == '.' {
        let b = s.as_bytes();
        return !(i > 0
            && i + 1 < b.len()
            && b[i - 1].is_ascii_digit()
            && b[i + 1].is_ascii_digit());
    }
    true
}

/// One ASCII number token. `count` is absent when the digits do not parse
/// or the token is an identifier fragment rather than a call count.
struct NumberToken {
    count: Option<usize>,
    /// Exclusive end, including a fractional part so those digits cannot
    /// be scanned again as their own count.
    end: usize,
}

/// Value and end offset of the ASCII number starting at byte `i` of `s`.
///
/// ',' + three-digit groups fold in as thousands separators, so "1,234"
/// reads 1234 instead of the "234" fragment a bare run scan reports. A
/// '.' with digits on both sides is the same token: the integer part is
/// the count ("12.50" is 12, "1,234.5" is 1234) and the fraction is not
/// a second count. A decimal glued to an identifier ("gpt-4.1",
/// "claude-3.5", "v1.2.3") is not a call count. `None` when `s[i]` is
/// not a digit.
fn number_at(s: &str, i: usize) -> Option<NumberToken> {
    let b = s.as_bytes();
    if i >= b.len() || !b[i].is_ascii_digit() {
        return None;
    }
    let mut end = i;
    while end < b.len() && b[end].is_ascii_digit() {
        end += 1;
    }
    while b.get(end).copied() == Some(b',')
        && b.get(end + 1).is_some_and(|c| c.is_ascii_digit())
        && b.get(end + 2).is_some_and(|c| c.is_ascii_digit())
        && b.get(end + 3).is_some_and(|c| c.is_ascii_digit())
    {
        end += 1;
        while end < b.len() && b[end].is_ascii_digit() {
            end += 1;
        }
    }
    let int_end = end;
    let mut fractional = false;
    if b.get(end).copied() == Some(b'.') && b.get(end + 1).is_some_and(|c| c.is_ascii_digit()) {
        fractional = true;
        end += 1;
        while end < b.len() && b[end].is_ascii_digit() {
            end += 1;
        }
    }
    if identifier_number(b, i, fractional) {
        return Some(NumberToken { count: None, end });
    }
    let digits: String = s[i..int_end]
        .bytes()
        .filter(|c| c.is_ascii_digit())
        .map(|c| c as char)
        .collect();
    Some(NumberToken {
        count: digits.parse().ok(),
        end,
    })
}

/// An identifier's numeric fragment, not a free-standing quantity.
///
/// "gpt-4.1" and "claude-3.5" are glued by a letter, '-' or '_'. The
/// last component of "v1.2.3" is glued by the dot the previous component
/// already consumed. " 12.50" and "12.0次" are quantities.
fn identifier_number(bytes: &[u8], i: usize, fractional: bool) -> bool {
    if i == 0 {
        return false;
    }
    let prev = bytes[i - 1];
    prev == b'.' || (fractional && (prev.is_ascii_alphabetic() || prev == b'-' || prev == b'_'))
}

/// Text after the last clause delimiter in `head`.
///
/// Both slice boundaries are char-aligned: `rfind(char)` returns a
/// boundary-aligned offset, and `len_utf8` skips the whole delimiter.
fn clause_before(head: &str) -> &str {
    let mut end = head.len();
    while let Some(i) = head[..end].rfind(CLAUSE_DELIMS) {
        if delim_cuts(head, i) {
            let skip = head[i..].chars().next().map_or(1, char::len_utf8);
            return &head[i + skip..];
        }
        end = i;
    }
    head
}

/// Text up to the next clause delimiter in `tail`.
fn clause_after(tail: &str) -> &str {
    let mut from = 0;
    while let Some(rel) = tail[from..].find(CLAUSE_DELIMS) {
        let i = from + rel;
        if delim_cuts(tail, i) {
            return &tail[..i];
        }
        from = i + tail[i..].chars().next().map_or(1, char::len_utf8);
    }
    tail
}

/// First digit run in the keyword's own following clause that is immediately
/// quantified ("42 次" / "42次").
///
/// For the verb-like needles ("调用", "tool call(s)") the count normally
/// *follows* the verb in the verb-object-counter word order ("调用工具 42
/// 次", "调用 mem_read 15 次"), and any digit before the verb is usually a
/// distractor (a version number, a retry count, a duration). Byte offsets
/// into an ASCII-digit run are char-aligned, so the slices are safe.
fn quantified_forward(tail: &str) -> Option<usize> {
    // Leave parenthesized totals to total_scan, which checks their
    // subject. Otherwise the loose 调用 match can undo that decision.
    let clause = clause_after(tail);
    let clause = clause
        .match_indices('(')
        .find(|(i, _)| clause[i + 1..].trim_start().starts_with('共'))
        .map_or(clause, |(i, _)| &clause[..i]);
    let bytes = clause.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            match number_at(clause, i) {
                Some(NumberToken {
                    count: Some(count),
                    end,
                }) => {
                    if clause[end..].trim_start().starts_with('次') {
                        return Some(count);
                    }
                    i = end;
                }
                Some(NumberToken { end, .. }) => {
                    // Overflow, or an identifier fragment such as
                    // "gpt-4.1". Skip the whole token, including a
                    // fraction, so those digits are not a later count.
                    i = end;
                }
                None => {
                    while i < bytes.len() && bytes[i].is_ascii_digit() {
                        i += 1;
                    }
                }
            }
        } else {
            i += 1;
        }
    }
    None
}

/// Strip the same count label before either a number or an annotation.
/// The noun list is longest-first because only one noun is stripped.
fn after_count_label(tail: &str) -> &str {
    let mut t = tail
        .trim_start()
        .trim_start_matches([':', '：'])
        .trim_start();
    for noun in ["总次数", "总数", "次数", "合计", "数", "次"] {
        if let Some(rest) = t.strip_prefix(noun) {
            t = rest.trim_start();
            break;
        }
    }
    t.trim_start_matches([':', '：']).trim_start()
}

/// Digits directly after the keyword, allowing whitespace, one quantifier
/// noun and colons: accepts "… 42 次", "…次数: 42", "…: 合计 42", "…: 42";
/// rejects "…: 无数据，耗时 15 分钟" and "…（成功 40，失败 2）共 42 次".
fn quantified_after(tail: &str) -> Option<usize> {
    let t = after_count_label(tail);
    let NumberToken { count, end } = number_at(t, 0)?;
    // The 个 classifier counts tools. Continue with the total patterns.
    if t[end..].trim_start().starts_with('个') {
        return None;
    }
    count
}

// A suffix such as 重试(共 7 次) counts retries even on a line that
// mentions tools. Accept annotations on the call itself, its quantity
// or its tool list. A later clause is outside that list.
fn call_annotation_subject(prefix: &str) -> bool {
    let prefix = prefix.trim_end();
    // In 调用工具 mem_read (共 8 次) the subject is a single tool.
    let name = after_count_label(prefix.strip_prefix("工具").unwrap_or(prefix));
    // A dangling quote can leave a count inside an unfinished tool name.
    let name = name
        .chars()
        .next()
        .filter(|&c| is_quote(c))
        .and_then(|quote| name[quote.len_utf8()..].strip_suffix(quote))
        .unwrap_or(name);
    name.is_empty()
        || name
            .bytes()
            .all(|b| b.is_ascii_alphanumeric() || matches!(b, b'_' | b'-' | b'.'))
        || prefix.ends_with("个工具")
        || tool_lists(prefix)
            .filter_map(|(rest, chinese)| chinese.then_some(rest))
            .last()
            .is_some_and(|list| !list.contains(['，', '。', '；', ';', '！', '？', '!', '?', '\n']))
}

/// A "total N times" pattern ("共 42 次") anywhere in `text`.
///
/// Hand-authored summaries put the total in a later clause than the
/// keyword ("工具调用（成功 40，失败 2）共 42 次") or behind tool names
/// ("调用 gpt-4o 与 mem_write，共 42 次"), where `quantified_after`'s
/// adjacency cannot reach — or in an earlier one ("共 42 次，工具调用
/// 全部成功"), which the clause-bounded look-back deliberately cannot
/// reach either, so the scan runs on both sides of the keyword. The 共
/// prefix distinguishes a total from an ordinal ("第 3 次"), and requiring
/// the quantified 次 to close the clause ("…共 42 次" / "…共 42 次，…")
/// keeps "共 3 次重试" — a total of *retries* — from being read as a
/// call count, on either side.
fn total_scan(text: &str, allow_annotation: bool) -> Option<usize> {
    let mut rest = text;
    while let Some(rel) = rest.find('共') {
        let after = &rest[rel + '共'.len_utf8()..];
        let t = after.trim_start();
        if let Some(NumberToken {
            count: Some(count),
            end,
        }) = number_at(t, 0)
        {
            let closes_clause = t[end..]
                .trim_start()
                .strip_prefix('次')
                .is_some_and(|behind| {
                    let behind = behind.trim_start();
                    let prefix = rest[..rel].trim_end();
                    let pair = prefix
                        .strip_suffix('(')
                        .map(|s| (s, ')'))
                        .or_else(|| prefix.strip_suffix('（').map(|s| (s, '）')));
                    if let Some((subject, close)) = pair {
                        if !allow_annotation || !call_annotation_subject(subject) {
                            return false;
                        }
                        if let Some(tail) = behind.strip_prefix(close) {
                            let tail = tail.trim_start();
                            return tail.is_empty() || tail.starts_with(CLAUSE_DELIMS);
                        }
                        return behind.starts_with([',', '，']);
                    }
                    behind.is_empty() || behind.starts_with(CLAUSE_DELIMS)
                });
            if closes_clause {
                return Some(count);
            }
        }
        rest = after;
    }
    None
}

/// Bytes of context a needle hit's scans may look at. A count and its
/// quantifier always sit next to the keyword, so a window keeps the
/// per-hit cost constant; that is what makes an unbounded occurrence
/// loop linear in the line length instead of quadratic, without capping
/// how many hits are considered (a cap silently drops a count carried
/// by a late hit).
///
/// The trade: a count separated from its keyword by more than this many
/// bytes with no clause delimiter in between is no longer seen, on
/// either side of the keyword. Every committed expectation and every
/// corpus row has the count within a few bytes (the longest is 141).
const SCAN_WINDOW: usize = 512;

/// First `max_bytes` of `s`, cut on a char boundary.
///
/// A cut that lands inside an ASCII-digit run drops the fragment: the
/// scans take digits while they last, so a truncated run would parse as
/// a smaller count instead of as no count.
fn window_from(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut i = max_bytes;
    while !s.is_char_boundary(i) {
        i -= 1;
    }
    let b = s.as_bytes();
    if i > 0 && b[i - 1].is_ascii_digit() && b.get(i).is_some_and(|c| c.is_ascii_digit()) {
        while i > 0 && b[i - 1].is_ascii_digit() {
            i -= 1;
        }
    }
    &s[..i]
}

/// Last `max_bytes` of `s`, cut on a char boundary.
///
/// Same digit-run guard as [`window_from`], on the left edge: a run that
/// continues past the cut is dropped whole rather than read as the
/// fragment that survived it.
fn window_to(s: &str, max_bytes: usize) -> &str {
    if s.len() <= max_bytes {
        return s;
    }
    let mut i = s.len() - max_bytes;
    while !s.is_char_boundary(i) {
        i += 1;
    }
    let b = s.as_bytes();
    if i > 0 && b[i - 1].is_ascii_digit() && b.get(i).is_some_and(|c| c.is_ascii_digit()) {
        while i < s.len() && b[i].is_ascii_digit() {
            i += 1;
        }
    }
    &s[i..]
}

/// Whether the needle hit at `pos..pos + hit_len` in `line` is negated or
/// a duration subject: the calls did not happen or were not recorded
/// ("无工具调用", "工具调用未记录"), or the keyword is the subject of a
/// duration ("工具调用耗时 15 分钟"). The number before such a hit
/// quantifies something else — retries, failures — so the backward total
/// scan must not attribute it to the keyword. The `无工具` / `没有工具`
/// endings also cover the loose `调用` needle hitting inside a negated
/// `工具调用`.
fn hit_is_negated(line: &str, pos: usize, hit_len: usize) -> bool {
    let back = line[..pos].trim_end();
    let tail = line[pos + hit_len..].trim_start();
    back.ends_with(['无', '未'])
        || back.ends_with("没有")
        || back.ends_with("无工具")
        || back.ends_with("没有工具")
        || back.ends_with("未记录")
        || back.ends_with("未记录工具")
        || tail.starts_with("未记录")
        || tail.starts_with("无记录")
        || tail.starts_with("耗时")
        || tail.starts_with("用时")
}

// Hide call keywords and totals inside tool names from every count scan.
// Use the list parser's quote boundaries and preserve byte offsets so the
// scan windows and the text following each name stay in the same place.
fn mask_quoted_tools(body: &str) -> std::borrow::Cow<'_, str> {
    use std::borrow::Cow;

    let mut scan = Cow::Borrowed(body);
    let mut offset = 0;
    for line in body.split_inclusive('\n') {
        offset += line.len();
        if !line.contains(is_quote) {
            continue;
        }
        let Some((rest, _)) = list_tail(line, "tools:") else {
            continue;
        };
        let start = offset - rest.len();
        for (a, b) in quoted_content_spans(rest) {
            scan.to_mut()
                .replace_range(start + a..start + b, &"x".repeat(b - a));
        }
    }
    scan
}

fn parse_count_from_body(body: &str) -> usize {
    let scan = mask_quoted_tools(body);
    let body = scan.as_ref();
    // The count is anchored to a call-count keyword, not "first number on
    // the line": the summary generator writes the duration before the
    // count ("Session 持续约 15 分钟，共 42 次工具调用（…）"), so a
    // first-number scan reports the minutes as the count.
    //
    // The needle loop is the OUTER one so a needle's specificity applies
    // across the whole body: the loose 调用 tail only gets a turn when the
    // tighter wordings are absent from every line, not just from the
    // first line that contains 调用. Within one hit the verb-like needles
    // first look for a count in their own following clause ("调用工具 42
    // 次" — the count follows the verb, so a digit before it is usually a
    // distractor); otherwise the number before the keyword wins over one
    // after it, and both word orders ("42 次工具调用" and "工具调用 42
    // 次") report the count.
    //
    // Both scans are bounded to the hit's own clause (#8308): look-back
    // stops at the last clause delimiter so a duration in the previous
    // clause cannot win, and fall-forward requires the digits to sit
    // directly after the keyword (modulo a quantifier noun and colon) so
    // digits inside tool names ("gpt-4o", "sqlite3") and parenthesised
    // breakdowns ("（成功 40，失败 2）") are skipped.
    for needle in COUNT_NEEDLES {
        let verb_like = matches!(*needle, "调用" | "tool call" | "tool calls");
        for line in body.lines() {
            // Every occurrence of the needle on the line, not just the first:
            // a hand-authored line can mention the verb before the count
            // carries it ("调用 mem_write 失败，随后调用 mem_read 15 次").
            // Bounded by SCAN_WINDOW rather than by an occurrence cap: each
            // hit's scans look at a constant-size window, so the loop stays
            // linear in the line length and every hit still gets a turn. An
            // unbounded window made one long unpunctuated line quadratic
            // (measured 71 s for a single 56 KB line vs 2.2 ms on main); an
            // occurrence cap fixed that but silently dropped a count carried
            // by a hit past the cap.
            for (pos, hit) in line.match_indices(needle) {
                let tail = window_from(&line[pos + hit.len()..], SCAN_WINDOW);
                let back = window_to(&line[..pos], SCAN_WINDOW);
                // A negated or duration-subject hit cannot carry this
                // keyword's count: "无工具调用" and "工具调用未记录" say
                // the calls did not happen or were not recorded, and
                // "工具调用耗时 15 分钟" makes the keyword the subject of
                // a duration. In all three the number before the keyword
                // belongs to something else ("共 5 次，重试失败，工具调用
                // 未记录" counts retries), so the backward total scan must
                // not fire for this hit, and the line may not donate its
                // total to the body-level last resort either.
                let suppressed = hit_is_negated(line, pos, hit.len());
                let forward = if verb_like {
                    quantified_forward(tail)
                } else {
                    None
                };
                if let Some(count) = forward {
                    return count;
                }
                if let Some(count) = quantified_back(back) {
                    return count;
                }
                if let Some(count) = quantified_after(tail) {
                    return count;
                }
                if let Some(count) = total_scan(tail, !suppressed) {
                    return count;
                }
                if !suppressed {
                    if let Some(count) = total_scan(back, true) {
                        return count;
                    }
                }
            }
        }
    }
    // Last resort: the count can sit on a line of its own, away from every
    // keyword ("…\n工具调用若干\n共 7 次"). All scans above are per-line.
    // Guarded on a keyword being present so a body that never mentions
    // tool calls ("网络错误 共 3 次") cannot report a non-zero count, and
    // restricted to lines without a negated keyword occurrence so a
    // suppressed line's total ("共 5 次，重试失败，工具调用未记录") cannot
    // come back through the body-wide scan.
    if COUNT_NEEDLES.iter().any(|n| body.contains(n)) {
        let eligible = body
            .lines()
            .filter(|line| {
                !COUNT_NEEDLES.iter().any(|needle| {
                    line.match_indices(*needle)
                        .any(|(pos, hit)| hit_is_negated(line, pos, hit.len()))
                })
            })
            .collect::<Vec<_>>()
            .join("\n");
        if let Some(count) = total_scan(&eligible, true) {
            return count;
        }
    }
    0
}

/// Last digit run in the keyword's own preceding clause that is separated
/// from the keyword only by whitespace, other digits and a quantifier noun
/// ("42 次工具调用", "共 15 次调用工具", "Session had 42 tool calls").
///
/// Anything else in the gap disqualifies the run, which is what keeps a
/// duration that shares the keyword's clause from being reported as the
/// count ("耗时 15 分钟 无工具调用" / "Session lasted 15 minutes
/// with no tool calls." read 0, not 15) — the gap of the count itself is
/// empty or a bare quantifier. Digits stay allowed in the gap so an
/// unparseable run (a hash- or ID-like token) is skipped instead of
/// discarding the already-parsed neighbour. Byte offsets into an
/// ASCII-digit run are char-aligned, so the slices are safe.
fn quantified_back(head: &str) -> Option<usize> {
    let clause = clause_before(head);
    // One backward pass instead of a forward scan per digit run: a run
    // qualifies exactly when nothing but gap characters follows it, i.e.
    // when it ends inside the clause's gap-only suffix. The per-run
    // forward scan was O(clause^2) on a clause made of digits and spaces.
    let gap_suffix = clause
        .char_indices()
        .rev()
        .take_while(|(_, c)| {
            c.is_whitespace() || c.is_ascii_digit() || matches!(c, '次' | '个' | '回')
        })
        .last()
        .map_or(clause.len(), |(i, _)| i);
    let bytes = clause.as_bytes();
    let mut found = None;
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i].is_ascii_digit() {
            match number_at(clause, i) {
                Some(NumberToken {
                    count: Some(count),
                    end,
                }) => {
                    if end >= gap_suffix {
                        found = Some(count);
                    }
                    i = end;
                }
                Some(NumberToken { end, .. }) => {
                    // An unparseable run, or an identifier fragment, is
                    // skipped instead of discarding the neighbour. The
                    // end includes a fractional part so "12.50" cannot
                    // be reported as 50.
                    i = end;
                }
                None => {
                    while i < bytes.len() && bytes[i].is_ascii_digit() {
                        i += 1;
                    }
                }
            }
        } else {
            i += 1;
        }
    }
    found
}

fn is_quote(c: char) -> bool {
    matches!(c, '`' | '\'' | '"')
}

/// Quoted tool names may contain annotations and commas; quotes only open at
/// the start of an entry or after list punctuation, so an apostrophe inside
/// an unquoted name does not hide later statistics.
fn starts_quote(prev: Option<char>, quote: char) -> bool {
    is_quote(quote)
        && prev
            .is_none_or(|c| c.is_whitespace() || matches!(c, ',' | '，' | ':' | '：' | '(' | '（'))
}

/// Byte ranges strictly inside a paired quote, computed once per list line.
/// An unmatched quote stays an ordinary character so a half-typed quote or
/// contraction cannot swallow later list separators and statistics.
fn quoted_content_spans(s: &str) -> Vec<(usize, usize)> {
    let mut spans = Vec::new();
    let mut chars = s.char_indices().peekable();
    let mut prev = None;
    while let Some((i, c)) = chars.next() {
        if starts_quote(prev, c) {
            let content_start = i + c.len_utf8();
            if let Some(rel_close) = s[content_start..].find(c) {
                let close = content_start + rel_close;
                spans.push((content_start, close));
                while let Some(&(j, _)) = chars.peek() {
                    if j <= close {
                        chars.next();
                    } else {
                        break;
                    }
                }
                prev = Some(c);
                continue;
            }
        }
        prev = Some(c);
    }
    spans
}

fn inside_spans(spans: &[(usize, usize)], pos: usize) -> bool {
    spans.iter().any(|&(start, end)| start <= pos && pos < end)
}

fn find_char_outside_quotes(s: &str, target: char, spans: &[(usize, usize)]) -> Option<usize> {
    s.char_indices()
        .find(|&(i, c)| c == target && !inside_spans(spans, i))
        .map(|(i, _)| i)
}

/// Recognize a closed parenthetical ASCII count in hand-edited or external
/// tool lists. An annotation inside quotes or followed by a closing quote
/// belongs to a tool name, not to trailing list statistics.
fn parenthetical_tool_count_start(rest: &str, spans: &[(usize, usize)]) -> Option<usize> {
    for (start, open) in rest.match_indices(['(', '（']) {
        if inside_spans(spans, start) {
            continue;
        }
        let Some(after_label) = rest[start + open.len()..].trim_start().strip_prefix('共') else {
            continue;
        };
        let close = if open == "(" { ')' } else { '）' };
        let Some((count, continuation)) = after_label.split_once(close) else {
            continue;
        };
        let count = count.trim_start();
        let Some(NumberToken { end, .. }) = number_at(count, 0) else {
            continue;
        };
        if count[end..].trim_start().starts_with('次')
            && !continuation.trim_start().starts_with(is_quote)
        {
            return Some(start);
        }
    }
    None
}

fn parse_list_entries(rest: &str, spans: &[(usize, usize)]) -> Vec<String> {
    let mut entries = Vec::new();
    let mut start = 0;
    for (i, c) in rest.char_indices() {
        if c == ',' && !inside_spans(spans, i) {
            entries.push(rest[start..i].trim().to_string());
            start = i + 1;
        }
    }
    entries.push(rest[start..].trim().to_string());
    entries
        .into_iter()
        .map(|s| {
            s.trim_matches(|c| matches!(c, '`' | '\'' | '"'))
                .trim()
                .to_string()
        })
        .filter(|s| !s.is_empty())
        .collect()
}

// Work on slices of the original line: both quote masking and the number
// scan use byte offsets. The first label owns the list even when a quoted
// tool name contains another label.
fn tool_lists(line: &str) -> impl Iterator<Item = (&str, bool)> {
    line.match_indices([':', '：']).filter_map(|(pos, colon)| {
        let label = line[..pos].trim_end();
        let rest = &line[pos + colon.len()..];
        if label.ends_with("使用工具类型") {
            return Some((rest, true));
        }
        // A longer identifier such as DevTools is not a list label.
        let word = label
            .rsplit(|c: char| c != '_' && !c.is_ascii_alphanumeric())
            .next()?;
        word.eq_ignore_ascii_case("tools").then_some((rest, false))
    })
}

fn list_tail<'a>(line: &'a str, prefix: &str) -> Option<(&'a str, bool)> {
    if prefix == "tools:" {
        return tool_lists(line).next();
    }
    // Only fold ASCII so byte offsets still index the original line.
    let pos = line.to_ascii_lowercase().find(prefix)?;
    Some((&line[pos + prefix.len()..], false))
}

fn parse_list_from_body(body: &str, prefix: &str) -> Vec<String> {
    for line in body.lines() {
        let Some((rest, tool_line)) = list_tail(line, prefix) else {
            continue;
        };
        let spans = quoted_content_spans(rest);
        let end = if tool_line {
            // The built-in generator separates the list from byte statistics
            // with a full-width comma.
            find_char_outside_quotes(rest, '，', &spans)
                .into_iter()
                .chain(parenthetical_tool_count_start(rest, &spans))
                .min()
                .unwrap_or(rest.len())
        } else {
            rest.len()
        };
        return parse_list_entries(&rest[..end], &spans);
    }
    Vec::new()
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::config::ConsolidationConfig;
    use crate::consolidation::{FactCategory, OwnedAuditEntry, run_consolidation_owned};

    fn timeline_service(log: &[u8]) -> (tempfile::TempDir, MemoryService) {
        let tmp = tempfile::tempdir().unwrap();
        let mut config = crate::config::AppConfig::default();
        config.memory.paths.base_dir = tmp.path().to_string_lossy().into_owned();
        config.memory.session.base_dir = tmp.path().join("sessions").to_string_lossy().into_owned();
        config.memory.mount.strategy = crate::mount::MountStrategyKind::Userland;
        config.memory.index.enabled = false;
        config.memory.git.enabled = false;
        config.memory.consolidation.enabled = false;
        let svc = MemoryService::new(config).unwrap();
        let logs = svc.mount.meta_dir.join("session-logs");
        std::fs::create_dir_all(&logs).unwrap();
        std::fs::write(logs.join("timeline-test.jsonl"), log).unwrap();
        (tmp, svc)
    }

    #[test]
    fn timeline_retains_last_valid_entries_in_file_order() {
        let (_tmp, svc) = timeline_service(
            concat!(
                r#"{"ts":"newest","tool":"mem_write","path":"first.md","ok":true}"#,
                "\r\nnot JSON\n\n",
                "null\n",
                r#"{"ts":"older","tool":"mem_read","path":"\u793a\u4f8b.md","ok":true}"#,
                "\n",
                r#"{"ts":"oldest","tool":"mem_read","path":"last.md","error":"missing"}"#,
            )
            .as_bytes(),
        );
        let tail =
            "[older] ✓ mem_read 示例.md\n[oldest] ✗ mem_read last.md\n       error: missing\n";
        assert_eq!(
            memory_timeline(&svc, "timeline-test", 2).unwrap(),
            format!("Timeline for session timeline-test (4 total entries, showing 2):\n\n{tail}")
        );
        assert_eq!(
            memory_timeline(&svc, "timeline-test", 0).unwrap(),
            "Timeline for session timeline-test (4 total entries, showing 0):\n\n"
        );
        assert_eq!(
            memory_timeline(&svc, "timeline-test", u32::MAX as usize).unwrap(),
            format!(
                "Timeline for session timeline-test (4 total entries, showing 4):\n\n[newest] ✓ mem_write first.md\n[] ✗  \n{tail}"
            )
        );
    }

    #[test]
    fn timeline_rejects_invalid_utf8_even_after_a_valid_entry() {
        let (_tmp, svc) = timeline_service(b"{\"tool\":\"mem_read\"}\n\xff\n");
        let error = memory_timeline(&svc, "timeline-test", 0).unwrap_err();
        assert!(
            matches!(error, MemoryError::Io(err) if err.kind() == std::io::ErrorKind::InvalidData)
        );
    }

    fn generated_summary(last_timestamp: &str) -> String {
        let entries: Vec<_> = ["mem_write", "mem_read", "mem_edit"]
            .into_iter()
            .enumerate()
            .map(|(i, tool)| OwnedAuditEntry {
                ts: if i == 0 {
                    "2026-10-01T10:00:00Z".into()
                } else {
                    last_timestamp.into()
                },
                tool: tool.into(),
                path: "notes/session.md".into(),
                ok: true,
                bytes: Some(10),
                error: None,
                trace_id: None,
            })
            .collect();
        let config = ConsolidationConfig {
            min_tool_calls: 3,
            episodic_enabled: false,
            ..Default::default()
        };
        run_consolidation_owned(&entries, "session-metadata-test", &config)
            .into_iter()
            .find(|fact| fact.category == FactCategory::Summary)
            .expect("consolidation must produce a session summary")
            .content
    }

    #[test]
    fn generated_summary_reports_tool_count_not_duration() {
        let body = generated_summary("2026-10-01T10:02:01Z");
        assert!(body.contains("2 分钟"), "{body}");
        assert_eq!(parse_count_from_body(&body), 3, "{body}");
    }

    #[test]
    fn generated_summary_lists_tools_without_statistics() {
        let body = generated_summary("2026-10-01T10:00:01Z");
        assert_eq!(
            parse_list_from_body(&body, "tools:"),
            ["mem_edit", "mem_read", "mem_write"],
            "{body}"
        );
    }

    #[test]
    fn hand_edited_chinese_summary_keeps_tool_names_without_counts() {
        for body in [
            "使用工具类型: mem_write, mem_read（共 42 次，其中成功 40 次）",
            "使用工具类型: `mem_write`, `mem_read` (共 42 次, 其中成功 40 次)",
        ] {
            assert_eq!(
                parse_list_from_body(body, "tools:"),
                ["mem_write", "mem_read"],
                "{body}"
            );
        }
        assert_eq!(
            parse_list_from_body("使用工具类型: mem_read(shared), mem_write", "tools:"),
            ["mem_read(shared)", "mem_write"],
        );
        assert_eq!(
            parse_list_from_body("使用工具类型: `mem_read（共 3 次）`, mem_write", "tools:"),
            ["mem_read（共 3 次）", "mem_write"],
        );
    }

    #[test]
    fn quoted_tool_names_keep_annotations_and_suffixes() {
        for (body, expected) in [
            (
                "工具调用: 使用工具类型: `read(共 42 次) v2`",
                vec!["read(共 42 次) v2"],
            ),
            (
                "工具调用: 使用工具类型: `read(共 42 次)`",
                vec!["read(共 42 次)"],
            ),
            ("工具调用: 使用工具类型: `read v2`", vec!["read v2"]),
            (
                "工具调用: 使用工具类型: \"read(共 42 次) v2\"",
                vec!["read(共 42 次) v2"],
            ),
            (
                "工具调用: 使用工具类型: 'read(共 42 次) v2'",
                vec!["read(共 42 次) v2"],
            ),
            (
                "工具调用: 使用工具类型: `read(共 42 次，其中成功 1 次) v2`, `write`",
                vec!["read(共 42 次，其中成功 1 次) v2", "write"],
            ),
            (
                "工具调用: 使用工具类型: `read(共 42 次, ok) v2`, `write`",
                vec!["read(共 42 次, ok) v2", "write"],
            ),
            (
                "工具调用: 使用工具类型: `read(共 42 次) v2`, `write` （共 10 次）",
                vec!["read(共 42 次) v2", "write"],
            ),
        ] {
            assert_eq!(parse_list_from_body(body, "tools:"), expected, "{body}");
        }
    }

    #[test]
    fn unterminated_quotes_and_file_lists_keep_expected_entries() {
        assert_eq!(
            parse_list_from_body(
                "使用工具类型: `read, write，总数据量 1234 bytes。",
                "tools:"
            ),
            ["read", "write"]
        );
        assert_eq!(
            parse_list_from_body(
                "使用工具类型: read, 'write，总数据量 1234 bytes。",
                "tools:"
            ),
            ["read", "write"]
        );
        assert_eq!(
            parse_list_from_body(
                "使用工具类型: don't, mem_write，总数据量 1234 bytes。",
                "tools:"
            ),
            ["don't", "mem_write"]
        );
        assert_eq!(
            parse_list_from_body("Files: \"a,b\", notes/c.md", "files:"),
            ["a,b", "notes/c.md"]
        );
        assert_eq!(
            parse_list_from_body("Files: `notes/a,b.md`, `notes/c.md`", "files:"),
            ["notes/a,b.md", "notes/c.md"]
        );
    }

    #[test]
    fn grouped_counts_do_not_split_tool_names() {
        for note in ["( 共 1,234 次)", "（\u{3000}共 1,234 次）"] {
            let body = format!("工具调用: 2 个工具，使用工具类型: mem_read, mem_write {note}");
            assert_eq!(parse_count_from_body(&body), 1234);
            assert_eq!(
                parse_list_from_body(&body, "tools:"),
                ["mem_read", "mem_write"]
            );
        }
    }

    #[test]
    fn full_width_clause_breaks_and_labelled_totals() {
        for stop in ['！', '？'] {
            for text in ["工具调用: 2 个工具，共 1,234 次", "工具调用（共 1,234 次）"]
            {
                assert_eq!(parse_count_from_body(&format!("{text}{stop}")), 1234);
            }
            let retry = format!("调用 mem_read{stop}重试 7 次");
            assert_eq!(parse_count_from_body(&retry), 0);
        }
        assert_eq!(parse_count_from_body("工具调用: 合计 1,234 次"), 1234);
        assert_eq!(
            parse_count_from_body("工具调用：合计：2 个工具，共 6 次"),
            6
        );
    }

    #[test]
    fn quoted_annotations_are_literal_even_before_a_suffix() {
        for quote in ['`', '\'', '"'] {
            for name in ["read(共 1,234 次), preview", "查询，导出（共 8 次） v2"] {
                let body = format!("工具调用: 2 个工具，使用工具类型: {quote}{name}{quote}, write");
                assert_eq!(parse_count_from_body(&body), 0);
                let annotated = format!("{body} (共 9 次)");
                assert_eq!(parse_count_from_body(&annotated), 9);
                assert_eq!(parse_list_from_body(&annotated, "tools:"), [name, "write"]);
            }
        }
    }

    #[test]
    fn double_quoted_tool_keeps_its_name_and_external_total() {
        let body = r#"工具调用: 使用工具类型: "read(共 42 次) v2""#;
        assert_eq!(parse_count_from_body(body), 0);
        assert_eq!(parse_list_from_body(body, "tools:"), ["read(共 42 次) v2"]);

        let body = r#"工具调用: 2 个工具，使用工具类型: write, "read(共 42 次)" (共 8 次)"#;
        assert_eq!(parse_count_from_body(body), 8);
        assert_eq!(
            parse_list_from_body(body, "tools:"),
            ["write", "read(共 42 次)"]
        );
    }

    #[test]
    fn only_strip_paired_quotes_before_a_tool_count() {
        for quote in ['`', '\'', '"'] {
            let paired = format!("调用 {quote}read{quote} (共 7 次)");
            let unclosed = format!("调用 {quote}read(共 42 次)");
            assert_eq!(parse_count_from_body(&paired), 7);
            assert_eq!(parse_count_from_body(&unclosed), 0);
            assert_eq!(parse_count_from_body(&format!("{unclosed}，共 7 次")), 7);
        }
    }

    #[test]
    fn tool_quantity_does_not_mask_a_reported_call_total() {
        for (body, expected) in [
            ("调用 1234 个工具，共 2,345 次", 2345),
            ("调用 1,234 个工具，共 2,345 次", 2345),
            ("工具调用: 1,234 个工具，共 2,345 次", 2345),
            ("调用 12.0 个工具，共 42 次", 42),
            ("调用 1,234 个工具", 0),
            ("工具调用总数: 1,234 次", 1234),
        ] {
            assert_eq!(parse_count_from_body(body), expected, "{body}");
        }
    }

    #[test]
    fn parenthesized_totals_survive_tool_quantity_and_list_parsing() {
        for annotation in ["(共 2,345 次)", "（共 2,345 次）", "(共 2,345.0 次)"] {
            let body = format!("工具调用: 3 个工具，使用工具类型: read, write, edit {annotation}");
            assert_eq!(parse_count_from_body(&body), 2345, "{body}");
            assert_eq!(
                parse_list_from_body(&body, "tools:"),
                ["read", "write", "edit"]
            );
        }
        assert_eq!(parse_count_from_body("(共 42 次)，工具调用全部成功"), 42);
        for body in [
            "工具调用: 3 个工具 (共 2 次重试)",
            "(共 42 次)，无工具调用",
            "工具调用: 3 个工具，共 42 次)",
            "工具调用: 3 个工具，使用工具类型: `read(共 42 次)`",
        ] {
            assert_eq!(parse_count_from_body(body), 0, "{body}");
        }
    }

    #[test]
    fn parenthesized_totals_belong_to_their_subject() {
        assert_eq!(parse_count_from_body("调用重试( 共 2 次)"), 0);
        for note in ["(共 1,234 次)", "（共 1,234 次）"] {
            for body in [
                format!("工具调用未记录，重试{note}"),
                format!("网络错误{note}，工具调用成功"),
                format!("无工具调用{note}"),
                format!("未记录工具调用{note}"),
                format!("工具调用{note}重试"),
                format!("工具调用: 3 个工具，重试 {note}"),
            ] {
                assert_eq!(parse_count_from_body(&body), 0, "{body}");
            }
            let body = format!("工具调用: 3 个工具，重试{note}，共 9 次");
            assert_eq!(parse_count_from_body(&body), 9);
            for label in ["工具调用", "工具调用总数：", "调用工具 mem_read "] {
                let body = format!("{label}{note}");
                assert_eq!(parse_count_from_body(&body), 1234, "{body}");
            }
        }
    }

    #[test]
    fn tool_list_stops_before_grouped_or_decimal_count() {
        for annotation in ["（共 1,234 次）", "(共 12.0 次)"] {
            let body = format!("使用工具类型: mem_read, mem_write{annotation}");
            assert_eq!(
                parse_list_from_body(&body, "tools:"),
                ["mem_read", "mem_write"],
                "{body}"
            );
        }
    }

    #[test]
    fn quoted_call_keywords_do_not_supply_a_total() {
        let body = r#"工具调用: 2 个工具，使用工具类型: don't, "v2 工具调用: 8 次, preview" (共 1,234 次)"#;
        assert_eq!(parse_count_from_body(body), 1234);
        assert_eq!(
            parse_list_from_body(body, "tools:"),
            ["don't", "v2 工具调用: 8 次, preview"]
        );

        let body = r#"Tools: "42 tool calls", write"#;
        assert_eq!(parse_count_from_body(body), 0);
        assert_eq!(
            parse_list_from_body(body, "tools:"),
            ["42 tool calls", "write"]
        );
    }

    #[test]
    fn tool_list_colon_keeps_quoted_counts_out_of_the_total() {
        for colon in [':', '：'] {
            let body = format!(
                r#"工具调用：2 个工具，使用工具类型{colon} "42 tool calls", write（共 1,234 次）"#
            );
            assert_eq!(parse_count_from_body(&body), 1234, "{body}");
            assert_eq!(
                parse_list_from_body(&body, "tools:"),
                ["42 tool calls", "write"]
            );
        }
        assert!(parse_list_from_body("使用工具类型说明: read", "tools:").is_empty());
    }

    #[test]
    fn tool_labels_preserve_quoted_names_before_the_actual_total() {
        for label in ["Tools：", "tOoLs :", "使用工具类型\u{3000}："] {
            let body = format!("{label} \"42 tool calls\", write\nSession had 1,234 tool calls.");
            assert_eq!(parse_count_from_body(&body), 1234, "{body}");
            assert_eq!(
                parse_list_from_body(&body, "tools:"),
                ["42 tool calls", "write"]
            );
        }
        assert!(parse_list_from_body("DevTools： console", "tools:").is_empty());
    }

    #[test]
    fn quoted_label_cannot_replace_the_enclosing_tool_list() {
        let body = "Tools: \"使用工具类型：7 tool calls, v2\", write\nSession had 9 tool calls.";
        assert_eq!(parse_count_from_body(body), 9);
        assert_eq!(
            parse_list_from_body(body, "tools:"),
            ["使用工具类型：7 tool calls, v2", "write"]
        );
    }

    #[test]
    fn parenthetical_tool_count_requires_ascii_digits_and_a_closing_delimiter() {
        for list in [
            "mem_read（共 1 次",
            "mem_read（共４２次）",
            "mem_read（共 1 次)",
        ] {
            assert_eq!(
                parenthetical_tool_count_start(list, &quoted_content_spans(list)),
                None,
                "{list}"
            );
        }
    }

    #[test]
    fn historical_english_summary_reads_count_after_duration() {
        let body = "Session lasted 2 minutes with 42 tool calls across 5 tools.\nTools: `mem_read`, `mem_write`\nFiles: `notes/session.md`";
        assert_eq!(parse_count_from_body(body), 42);
        assert_eq!(
            parse_list_from_body(body, "tools:"),
            ["mem_read", "mem_write"]
        );
        assert_eq!(parse_list_from_body(body, "files:"), ["notes/session.md"]);
        assert_eq!(parse_count_from_body("total tool calls: 42"), 42);
    }

    #[test]
    fn losing_summary_does_not_read_past_a_complete_buffered_header() {
        use std::io::Cursor;

        let mut content = Vec::new();
        let newest = read_session(
            Cursor::new("---\ncreated_at: 2026-02-01T00:00:00Z\n---\nnew"),
            "new.md".into(),
            None,
            &mut content,
        )
        .unwrap()
        .unwrap();
        let header = "---\ncreated_at: 2026-01-01T00:00:00Z\n---\n";
        // End the first read inside a multi-byte body character.
        let padding = "x".repeat(SUMMARY_PREFIX_BYTES - header.len() - 1);
        let mut reader = Cursor::new(format!("{header}{padding}{}", "正文".repeat(4096)));
        let skipped =
            read_session(&mut reader, "old.md".into(), Some(&newest), &mut content).unwrap();
        assert!(skipped.is_none());
        assert_eq!(reader.position(), SUMMARY_PREFIX_BYTES as u64);
    }

    #[test]
    fn parse_frontmatter_basic() {
        let content = "---\nsession_id: ses_abc\ncreated_at: 2026-06-11T10:00:00Z\n---\nBody";
        let (session_id, created_at) = session_fields(content).unwrap();
        assert_eq!(session_id, Some("ses_abc"));
        assert_eq!(created_at, "2026-06-11T10:00:00Z");
    }

    #[test]
    fn extract_body_works() {
        let content = "---\nid: x\n---\n\nSession had 42 tool calls.";
        let body = extract_body(content);
        assert!(body.contains("42 tool calls"));
    }

    #[test]
    fn extract_body_closing_fence_without_trailing_newline() {
        // GH-3580: a summary that ends at its closing fence has no body, so
        // the counts parsed out of it stay zero instead of reading frontmatter
        // values as if they were body text.
        let content = "---\nid: x\n---";
        assert_eq!(extract_body(content), "");
        assert_eq!(
            extract_body("---\nid: x\n---\nSession had 42 tool calls."),
            "Session had 42 tool calls."
        );
    }

    #[test]
    fn parse_count_from_body_finds_number() {
        let body = "Session had 42 tool calls across 5 tools.";
        assert_eq!(parse_count_from_body(body), 42);
    }

    #[test]
    fn parse_count_chinese() {
        let body = "共 15 次工具调用";
        assert_eq!(parse_count_from_body(body), 15);
    }

    #[test]
    fn parse_count_returns_zero_when_not_found() {
        let body = "No tool calls mentioned here.";
        assert_eq!(parse_count_from_body(body), 0);
    }

    #[test]
    fn parse_count_generator_format_reports_calls_not_minutes() {
        // Regression: the summary generator writes the duration before the
        // call count, so the old first-number scan reported the minutes.
        let body = "Session 持续约 15 分钟，共 42 次工具调用（40 成功，2 失败），使用工具类型: `mem_write`，总数据量 1234 bytes。";
        assert_eq!(parse_count_from_body(body), 42);
    }

    #[test]
    fn parse_count_accepts_count_after_keyword_word_order() {
        // Free-form and agent-authored summaries also put the count after
        // the keyword; the exact-substring fallback of this PR's first
        // revision returned 0 for these (main's loose tail already
        // handled them). The needle table keeps the precision (a bare
        // duration line still reports 0) while restoring the recall.
        assert_eq!(parse_count_from_body("工具调用 42 次"), 42);
        assert_eq!(parse_count_from_body("本次会话共 15 次调用工具"), 15);
    }

    #[test]
    fn parse_count_skips_unparseable_runs_without_losing_the_count() {
        // A hash- or ID-like token between the count and the keyword must
        // not discard the count: a look-back that only kept the last
        // parseable run clobbered a good value with None in an
        // intermediate revision of this patch when a later, unparseable
        // run appeared.
        assert_eq!(
            parse_count_from_body("42 99999999999999999999999999 次工具调用"),
            42
        );
    }

    #[test]
    fn parse_count_duration_without_call_keyword_is_zero() {
        // The old "any line containing 次" fallback reported the minutes of
        // a plain duration line as the call count.
        assert_eq!(parse_count_from_body("第一次尝试，耗时 15 分钟"), 0);
    }

    #[test]
    fn parse_count_fact_title_and_other_english_forms() {
        // Fact titles and non-canonical English phrasings carried the same
        // duration-first trap as the generator line; the keyword anchoring
        // fixes them all (pinned so the behaviour cannot silently regress).
        assert_eq!(parse_count_from_body("活跃会话 15 分钟，42 次工具调用"), 42);
        assert_eq!(
            parse_count_from_body("Session 持续约 <1 分钟，共 7 次工具调用（…）"),
            7
        );
        assert_eq!(
            parse_count_from_body("Session lasted 15 minutes with 42 tool calls."),
            42
        );
    }

    #[test]
    fn parse_count_clause_bounded_shapes() {
        // The #8308 matrix: hand-authored summaries where the unbounded
        // in-line digit scans misread the shape. Look-back must stay inside
        // the keyword's own clause, and the fall-forward must not walk into
        // tool names or parenthesised breakdowns.
        // A quantifier noun between keyword and number must not break the
        // parse (the strict-adjacency variant of the fix returned 0 here).
        assert_eq!(parse_count_from_body("工具调用次数: 42"), 42);
        // Negated keyword: the duration in the following clause must not be
        // reported as the count.
        assert_eq!(
            parse_count_from_body("本次会话未产生工具调用，持续 15 分钟"),
            0
        );
        // Digits inside tool names must not be picked up on either side.
        assert_eq!(
            parse_count_from_body("调用 gpt-4o 与 mem_write，共 42 次"),
            42
        );
        assert_eq!(parse_count_from_body("调用 sqlite3 共 42 次"), 42);
        // A parenthesised success/failure breakdown sits between keyword and
        // the total; the total must win.
        assert_eq!(
            parse_count_from_body("工具调用（成功 40，失败 2）共 42 次"),
            42
        );
    }

    #[test]
    fn parse_count_verb_forward_shapes() {
        // Verb-object-counter word order: the count follows the verb, and a
        // digit before the verb (retry count, duration, version number) is a
        // distractor. The clause-bounded look-back alone regressed all of
        // these to 0 because the loose 调用 needle had no route at all to a
        // count that follows it (the recall rows tracked on #8308).
        assert_eq!(parse_count_from_body("调用工具 42 次"), 42);
        assert_eq!(parse_count_from_body("本次会话调用工具 42 次。"), 42);
        assert_eq!(parse_count_from_body("本次会话共调用工具 42 次"), 42);
        assert_eq!(parse_count_from_body("调用 mem_read 15 次"), 15);
        // Two per-tool counts in one line: the first clause's count is the
        // best a single-number answer can do without summing.
        assert_eq!(
            parse_count_from_body("调用 mem_write 7 次，mem_read 3 次"),
            7
        );
        // Synonym quantifier nouns after the keyword (合计, 总数).
        assert_eq!(parse_count_from_body("工具调用合计 42 次"), 42);
        assert_eq!(parse_count_from_body("工具调用总数 42"), 42);
        // A distractor digit before the verb must not win over the forward
        // count.
        assert_eq!(parse_count_from_body("gpt-5 调用 12 次"), 12);
        assert_eq!(parse_count_from_body("重试 3 次后调用工具 42 次"), 42);
        assert_eq!(parse_count_from_body("耗时 15 分钟后调用工具 42 次"), 42);
        assert_eq!(parse_count_from_body("第 3 次尝试中共调用工具 42 次"), 42);
        assert_eq!(
            parse_count_from_body("使用 claude-3.5-sonnet，调用 mem_read 15 次"),
            15
        );
    }

    #[test]
    fn parse_count_ascii_colon_bounds_the_clause() {
        // The ASCII colon is a clause delimiter like the fullwidth one, so a
        // duration (or error count, or version) in the colon-separated
        // prefix cannot be picked up as the count.
        assert_eq!(parse_count_from_body("使用 gpt-4.1: 调用工具 42 次"), 42);
        assert_eq!(parse_count_from_body("耗时 15 分钟: 工具调用 42 次"), 42);
        assert_eq!(parse_count_from_body("Duration 15 min: tool calls 42"), 42);
        assert_eq!(parse_count_from_body("Errors 3: tool calls 42"), 42);
        assert_eq!(parse_count_from_body("失败 2 次: 工具调用 42 次"), 42);
        assert_eq!(parse_count_from_body("Notes v1.2: tool calls 42"), 42);
    }

    #[test]
    fn parse_count_ignores_totals_of_other_things() {
        // "共 N 次" quantifying retries, not tool calls: the quantified 次
        // must close its clause for total_scan to accept it.
        // Remaining out-of-scope rows are tracked on #8308.
        assert_eq!(
            parse_count_from_body("耗时 15 分钟，调用若干\n共 42 次工具调用"),
            42
        );
        assert_eq!(parse_count_from_body("耗时 15 分钟，调用了 3 个工具"), 0);
        assert_eq!(parse_count_from_body("工具调用次数未知，耗时 15 分钟"), 0);
        assert_eq!(parse_count_from_body("次工具调用: 无数据，耗时 15 分钟"), 0);
        assert_eq!(parse_count_from_body("工具调用失败，共 3 次重试"), 0);
        assert_eq!(
            parse_count_from_body("未记录工具调用，共 15 次重试后放弃"),
            0
        );
    }

    #[test]
    fn parse_count_second_needle_occurrence_on_the_line() {
        // line.find() only ever tried the needle's FIRST occurrence, so a line
        // that mentions the verb before the count carries it read 0 (the
        // multi-occurrence recall rows tracked on #8308).
        assert_eq!(
            parse_count_from_body("调用 mem_write 失败，随后调用 mem_read 15 次"),
            15
        );
        assert_eq!(
            parse_count_from_body("先调用 mem_write，再调用 mem_read 15 次"),
            15
        );
        assert_eq!(
            parse_count_from_body("工具调用失败，重试后调用 mem_read 15 次"),
            15
        );
        assert_eq!(
            parse_count_from_body("调用 mem_write（未成功），调用 mem_read 15 次"),
            15
        );
        assert_eq!(
            parse_count_from_body("本次调用工具：mem_write、mem_read，共调用 42 次"),
            42
        );
        // The total may also sit in a clause BEFORE the keyword, where the
        // clause-bounded look-back deliberately cannot reach it.
        assert_eq!(parse_count_from_body("共 42 次，工具调用全部成功"), 42);
        // The 次-closes-its-clause guard still rejects a total of retries.
        assert_eq!(
            parse_count_from_body("共 3 次重试后放弃，未产生工具调用"),
            0
        );
    }

    #[test]
    fn parse_count_duration_in_the_keywords_own_clause_is_not_a_count() {
        // The look-back run has to be the keyword's own quantifier, so a duration
        // sharing the clause cannot be reported as the count (the duration rows
        // tracked on #8308).
        assert_eq!(parse_count_from_body("耗时 15 分钟 无工具调用"), 0);
        assert_eq!(parse_count_from_body("耗时 15 分钟 调用 mem_read"), 0);
        assert_eq!(parse_count_from_body("耗时 15 分钟 工具调用若干"), 0);
        assert_eq!(
            parse_count_from_body("Session lasted 15 minutes with no tool calls."),
            0
        );
        // A real count in the same clause still wins over the duration.
        assert_eq!(
            parse_count_from_body("Session 持续 15 分钟 共 42 次工具调用"),
            42
        );
        assert_eq!(parse_count_from_body("耗时 2 小时 共 5 次调用"), 5);
        // The committed overflow behaviour is unchanged: digits stay allowed in
        // the gap, so an unparseable run does not hide its parseable neighbour.
        assert_eq!(
            parse_count_from_body("42 99999999999999999999999999 次工具调用"),
            42
        );
    }

    /// A decimal is one number. The integer part is the count; the
    /// fractional digits are not a second count, and a version token is
    /// not a count at all.
    #[test]
    fn decimal_tool_call_counts_are_one_number() {
        let rows = [
            ("工具调用 12.0 次", 12),
            ("工具调用 12.00 次", 12),
            ("工具调用 12.5 次", 12),
            ("工具调用 12.50 次", 12),
            ("Session had 12.0 tool calls", 12),
            ("Session had 12.5 tool calls", 12),
            ("Session had 12.50 tool calls", 12),
            ("42.0 tool calls", 42),
            ("12.0次工具调用", 12),
            ("共 1,234.0 次工具调用", 1234),
            ("共 1,234.5 次工具调用", 1234),
            ("共 12.5 次，工具调用全部成功", 12),
            ("tool calls: 12.0", 12),
            ("total tool calls: 12.0", 12),
            ("工具调用次数: 12.0", 12),
            ("工具调用总数 12.0", 12),
            ("调用 gpt-4.1 次", 0),
            ("used claude-3.5 tool calls", 0),
            ("used v1.2.3 tool calls", 0),
            ("调用 gpt-4.1 15 次", 15),
            ("使用 claude-3.5，调用 mem_read 15 次", 15),
            ("使用 gpt-4.1: 调用工具 42 次", 42),
            ("Session used claude-3.5 with 12 tool calls", 12),
            ("共 1,234 次工具调用", 1234),
            // A sentence period still splits the clause, so the digits
            // before it are not the keyword's count.
            ("Session had 42. tool calls", 0),
        ];
        for (body, expected) in rows {
            assert_eq!(parse_count_from_body(body), expected, "{body}");
        }
    }

    /// The 100-row differential corpus: every committed expectation,
    /// #8308's declared rows, the multi-occurrence and duration rows,
    /// and the adversarial tail. Rows whose comment below says "recorded" are
    /// not scored - their value is a disclosed remainder (tracked on
    /// #8308), pinned here so drift is visible. This table is what makes
    /// the corpus number in the PR discussion reproducible without
    /// rebuilding it out of review prose.
    #[test]
    fn parse_count_differential_corpus() {
        let rows: &[(&str, usize)] = &[
            ("Session had 42 tool calls across 5 tools.", 42),
            ("共 15 次工具调用", 15),
            ("No tool calls mentioned here.", 0),
            (
                "Session 持续约 15 分钟，共 42 次工具调用（40 成功，2 失败），使用工具类型: `mem_write`，总数据量 1234 bytes。",
                42,
            ),
            ("工具调用 42 次", 42),
            ("本次会话共 15 次调用工具", 15),
            ("42 99999999999999999999999999 次工具调用", 42),
            ("第一次尝试，耗时 15 分钟", 0),
            ("活跃会话 15 分钟，42 次工具调用", 42),
            ("Session 持续约 <1 分钟，共 7 次工具调用（…）", 7),
            ("Session lasted 15 minutes with 42 tool calls.", 42),
            ("工具调用次数: 42", 42),
            ("本次会话未产生工具调用，持续 15 分钟", 0),
            ("调用 gpt-4o 与 mem_write，共 42 次", 42),
            ("调用 sqlite3 共 42 次", 42),
            ("工具调用（成功 40，失败 2）共 42 次", 42),
            ("调用工具 42 次", 42),
            ("本次会话调用工具 42 次。", 42),
            ("本次会话共调用工具 42 次", 42),
            ("调用 mem_read 15 次", 15),
            ("调用 mem_write 7 次，mem_read 3 次", 7),
            ("工具调用合计 42 次", 42),
            ("工具调用总数 42", 42),
            ("gpt-5 调用 12 次", 12),
            ("重试 3 次后调用工具 42 次", 42),
            ("耗时 15 分钟后调用工具 42 次", 42),
            ("第 3 次尝试中共调用工具 42 次", 42),
            ("使用 claude-3.5-sonnet，调用 mem_read 15 次", 15),
            ("使用 gpt-4.1: 调用工具 42 次", 42),
            ("耗时 15 分钟: 工具调用 42 次", 42),
            ("Duration 15 min: tool calls 42", 42),
            ("Errors 3: tool calls 42", 42),
            ("失败 2 次: 工具调用 42 次", 42),
            ("Notes v1.2: tool calls 42", 42),
            ("耗时 15 分钟，调用若干\n共 42 次工具调用", 42),
            ("耗时 15 分钟，调用了 3 个工具", 0),
            ("工具调用次数未知，耗时 15 分钟", 0),
            ("次工具调用: 无数据，耗时 15 分钟", 0),
            ("工具调用失败，共 3 次重试", 0),
            ("未记录工具调用，共 15 次重试后放弃", 0),
            // Multi-occurrence lines: the count rides a later hit of the
            // needle, which a first-occurrence-only look-up never saw.
            ("调用 mem_write（未成功），调用 mem_read 15 次", 15),
            ("调用 mem_write 失败，随后调用 mem_read 15 次", 15),
            ("先调用 mem_write，再调用 mem_read 15 次", 15),
            ("工具调用失败，重试后调用 mem_read 15 次", 15),
            ("本次调用工具：mem_write、mem_read，共调用 42 次", 42),
            ("共 42 次，工具调用全部成功", 42),
            ("共 3 次重试后放弃，未产生工具调用", 0),
            // Duration in the keyword's own clause must not leak as the
            // count: the look-back run has to be the keyword's quantifier.
            ("耗时 15 分钟 无工具调用", 0),
            ("耗时 15 分钟 调用 mem_read", 0),
            ("耗时 15 分钟 工具调用若干", 0),
            ("持续 15 分钟 本次会话未产生工具调用", 0),
            ("本次会话 15 分钟 未产生任何调用", 0),
            ("Session lasted 15 minutes with no tool calls.", 0),
            ("Session 持续 15 分钟 共 42 次工具调用", 42),
            ("耗时 2 小时 共 5 次调用", 5),
            ("42 99999999999999999999999999 次工具调用", 42),
            // A ',' between digits folds into the number instead of
            // cutting the clause: the "234" fragment must not parse as
            // the count.
            ("共 1,234 次工具调用", 1234),
            // #8308 declared remainders: recorded, not scored.
            ("Tool Calls: 42", 0),
            // A tool measure right after the verb is not a call count.
            ("本次调用 3 个工具", 0),
            ("调用 mem_write 7 次，mem_read 3 次（合计 10 次）", 7),
            // A negated hit cannot borrow the total before it: the 共 5 次
            // counts retries, and 未记录 says the calls were not recorded.
            ("共 5 次，重试失败，工具调用未记录", 0),
            ("共 3 次失败，随后工具调用 42 次", 42),
            ("共 42 次，无工具调用", 0),
            ("共 3 次重试，未产生工具调用", 0),
            ("共 12 次，工具调用耗时 15 分钟", 0),
            ("调用 mem_read 15 次，随后调用 mem_write 42 次", 15),
            (
                "工具调用失败，重试后调用 mem_read 15 次，再调用 mem_write 7 次",
                15,
            ),
            ("共 42 次工具调用，其中调用 mem_read 15 次", 42),
            // A tool measure right after the verb is not a call count.
            ("调用 3 个工具", 0),
            ("调用了 3 个工具", 0),
            ("本次会话调用 5 个工具，共 42 次", 42),
            // Recorded: a real 共 N 次 total outranks the tool measure
            // even when it totals fewer calls (#8308).
            ("调用 5 个工具，共 3 次", 3),
            ("第 2 次工具调用耗时 15 分钟", 2),
            ("耗时 15 分钟，工具调用 42 次", 42),
            ("工具调用耗时 15 分钟，共 42 次", 42),
            ("Session 持续 15 分钟，42 tool calls", 42),
            ("15 分钟 42 次工具调用", 42),
            ("1 tool call only", 1),
            ("tool calls: 42", 42),
            ("Total: 42 tool calls in 15 minutes", 42),
            ("42 tool calls, 15 minutes", 42),
            ("The session made 42 tool calls over 15 minutes.", 42),
            ("15 minutes, 42 tool calls", 42),
            ("", 0),
            ("\n\n", 0),
            ("工具调用", 0),
            ("调用", 0),
            ("共 次工具调用", 0),
            ("工具调用\u{7f}\u{1f600} 42 次", 42),
            ("调用次数：４２", 0),
            ("工具调用 0 次", 0),
            ("共 0 次，无工具调用", 0),
            ("工具调用 9999999999999999999999999 次", 0),
            ("第一行 耗时 15 分钟\n第二行 工具调用 42 次", 42),
            ("工具调用 42 次\n耗时 15 分钟", 42),
            ("耗时 15 分钟\n工具调用若干\n共 7 次", 7),
            // Recorded: the body-level fallback is keyword-guarded, so a
            // keyword-less "共 N 次" reads 0 where main reads the number
            // (#8308 - the guard trades main parity for precision).
            ("网络错误 共 3 次", 0),
            ("重试 共 5 次", 0),
            ("用户提问 共 12 次", 0),
            ("本次会话无异常\n用户提问 共 12 次", 0),
        ];
        for (body, expected) in rows {
            assert_eq!(parse_count_from_body(body), *expected, "body: {body:?}");
        }
    }

    #[test]
    fn parse_count_survives_dense_occurrence_lines() {
        // An occurrence cap would silently drop a count carried by a hit
        // past the cap: forty hits that carry nothing, then the one that
        // carries the count. Each shape routes through a single needle
        // (dense_cjk / dense_loose -> 调用, dense_tight -> 工具调用), so
        // every hit is load-bearing.
        let dense_cjk = format!("{}调用 mem_read 42 次", "调用 mem_read 1 回。".repeat(40));
        assert_eq!(parse_count_from_body(&dense_cjk), 42);
        let dense_loose = format!("{}调用 mem_read 42 次", "调用 mem_read。".repeat(40));
        assert_eq!(parse_count_from_body(&dense_loose), 42);
        let dense_tight = format!("{}工具调用 42 次", "工具调用 x。".repeat(40));
        assert_eq!(parse_count_from_body(&dense_tight), 42);
    }

    #[test]
    fn parse_count_window_cut_never_reads_a_digit_fragment() {
        // SCAN_WINDOW cuts on a char boundary, but a cut that lands inside
        // an ASCII-digit run would leave a fragment that parses as a
        // smaller count. Both window edges drop a straddling run whole, so
        // the count degrades to the documented 0 instead of to a plausible
        // wrong number ("... 42 次" cut after the 4 must not read 4).
        let g = |n: usize| " ".repeat(n);
        // Forward edge (window_from on the tail), just past the cut.
        assert_eq!(parse_count_from_body(&format!("调用{}42 次", g(511))), 0);
        assert_eq!(
            parse_count_from_body(&format!("调用{}1234567890 次", g(503))),
            0
        );
        // Backward edge (window_to on the look-back), just past the cut.
        assert_eq!(
            parse_count_from_body(&format!("42 次{}工具调用", g(507))),
            0
        );
        assert_eq!(
            parse_count_from_body(&format!("123456789012 次{}工具调用", g(500))),
            0
        );
        // Positive controls: just inside the window nothing is given up.
        assert_eq!(parse_count_from_body(&format!("调用{}42 次", g(510))), 42);
        assert_eq!(
            parse_count_from_body(&format!("调用{}1234567890 次", g(502))),
            1234567890
        );
        assert_eq!(
            parse_count_from_body(&format!("42 次{}工具调用", g(506))),
            42
        );
        assert_eq!(
            parse_count_from_body(&format!("123456789012 次{}工具调用", g(496))),
            123456789012
        );
    }

    #[test]
    fn parse_count_digit_heavy_clause_is_linear_bounded() {
        // The look-back's gap check is one backward pass, not a forward
        // scan per digit run, so a long delimiter-free numeric clause
        // costs one pass instead of quadratic rescans (a space-separated
        // paste of timings is the realistic shape).
        let digit_heavy = format!("{} tool calls", "1 ".repeat(28_000));
        let t0 = std::time::Instant::now();
        let n = parse_count_from_body(&digit_heavy);
        let dt = t0.elapsed();
        assert_eq!(n, 1);
        assert!(
            dt.as_millis() < 3_000,
            "56KB digit clause took {dt:?} (quadratic regression)"
        );
    }

    /// Guards the writer/reader contract, not just the parser: if
    /// rule_session_summary's wording changes, this fails, whereas the
    /// fixture-based tests above would stay green and drift silently.
    #[test]
    fn summary_count_round_trips_through_the_real_generator() {
        use crate::config::ConsolidationConfig;
        use crate::consolidation::{FactCategory, OwnedAuditEntry, run_consolidation_owned};

        // 7 calls spread over 12 minutes, so the duration and the count
        // differ and a first-number scan cannot pass by coincidence.
        let entries: Vec<OwnedAuditEntry> = (0..7usize)
            .map(|i| OwnedAuditEntry {
                ts: format!("2026-10-19T10:{:02}:00+00:00", i * 2),
                tool: if i % 2 == 0 { "mem_write" } else { "mem_read" }.to_string(),
                path: "notes/a.md".to_string(),
                ok: i != 3,
                bytes: Some(100),
                error: None,
                trace_id: None,
            })
            .collect();

        let facts =
            run_consolidation_owned(&entries, "round-trip", &ConsolidationConfig::default());
        let summary = facts
            .iter()
            .find(|f| f.category == FactCategory::Summary)
            .expect("rule_session_summary always emits one summary fact");

        let md = summary.to_markdown(); // exactly what writer.rs puts on disk
        assert_eq!(parse_count_from_body(extract_body(&md)), entries.len());
    }

    #[test]
    fn memory_sessions_skips_external_and_same_dir_symlinks() {
        let (_tmp, svc) = timeline_service(b"");
        let outside = tempfile::tempdir().unwrap();
        let outside_summary = outside.path().join("outside.md");
        std::fs::write(
            &outside_summary,
            "---\nsession_id: ses_outside\ncreated_at: 2026-10-19T12:00:00Z\n---\nOUTSIDE_SECRET_BODY\n",
        )
        .unwrap();

        let summary_dir = svc.mount.root.join("facts").join("summary");
        std::fs::create_dir_all(&summary_dir).unwrap();
        let real_summary = summary_dir.join("real.md");
        std::fs::write(
            &real_summary,
            "---\nsession_id: ses_real\ncreated_at: 2026-10-19T10:00:00Z\n---\nREAL_BODY\n",
        )
        .unwrap();
        std::os::unix::fs::symlink(&outside_summary, summary_dir.join("leak.md")).unwrap();
        std::os::unix::fs::symlink(&real_summary, summary_dir.join("alias.md")).unwrap();

        let out = memory_sessions(&svc, 10).unwrap();
        assert!(out.contains("ses_real"), "real summary missing: {out}");
        assert!(
            !out.contains("OUTSIDE_SECRET_BODY") && !out.contains("ses_outside"),
            "external symlink leaked into memory_sessions: {out}"
        );
        let parsed: serde_json::Value = serde_json::from_str(&out).unwrap();
        assert_eq!(
            parsed.as_array().unwrap().len(),
            1,
            "same-dir symlink must not duplicate session entry: {out}"
        );
    }

    #[test]
    fn memory_timeline_rejects_external_and_same_dir_symlinks() {
        let (_tmp, svc) = timeline_service(
            concat!(
                r#"{"ts":"2026-10-19T10:00:00Z","tool":"mem_write","path":"notes/ok.md","ok":true}"#,
                "\n"
            )
            .as_bytes(),
        );
        let outside = tempfile::tempdir().unwrap();
        let outside_log = outside.path().join("secret.jsonl");
        std::fs::write(
            &outside_log,
            concat!(
                r#"{"ts":"2026-10-19T11:00:00Z","tool":"mem_read","path":"OUTSIDE_SECRET","ok":true}"#,
                "\n"
            ),
        )
        .unwrap();

        let logs = svc.mount.meta_dir.join("session-logs");
        std::os::unix::fs::symlink(&outside_log, logs.join("ses_outside.jsonl")).unwrap();
        std::os::unix::fs::symlink(
            logs.join("timeline-test.jsonl"),
            logs.join("ses_alias.jsonl"),
        )
        .unwrap();

        let err_ext = memory_timeline(&svc, "ses_outside", 10).unwrap_err();
        assert!(
            matches!(err_ext, MemoryError::PathOutsideMount(_)),
            "expected PathOutsideMount for external symlink, got {err_ext:?}"
        );
        let err_same = memory_timeline(&svc, "ses_alias", 10).unwrap_err();
        assert!(
            matches!(err_same, MemoryError::PathOutsideMount(_)),
            "expected PathOutsideMount for same-dir symlink, got {err_same:?}"
        );
        let ok = memory_timeline(&svc, "timeline-test", 10).unwrap();
        assert!(ok.contains("notes/ok.md"));
    }
}
