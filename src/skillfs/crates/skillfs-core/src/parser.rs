use std::io::Read;
use std::path::Path;
use std::sync::LazyLock;

use regex::Regex;
use thiserror::Error;

use crate::{ParamType, Parameter, ParseStatus, ReturnField, SkillEntry, SkillMetadata};

// ---------------------------------------------------------------------------
// Public API
// ---------------------------------------------------------------------------

#[derive(Debug, Error)]
pub enum ParseError {
    #[error("I/O error: {0}")]
    IoError(#[from] std::io::Error),
    #[error("file too large: {size} bytes (max {max})")]
    FileTooLarge { size: usize, max: usize },
}

/// Parse a SKILL.md file from its content string.
///
/// `dir_name` is used as fallback for the skill name when frontmatter is missing.
///
/// This function **never** returns `Err` — it always produces a `SkillEntry`
/// with an appropriate `ParseStatus`.
pub fn parse_skill_md(content: &str, dir_name: &str) -> SkillEntry {
    // A UTF-8 BOM (emitted by some editors) must not defeat fence
    // detection: strip it before any content inspection.
    let content = content.strip_prefix('\u{feff}').unwrap_or(content);

    // Handle empty content
    if content.trim().is_empty() {
        let metadata = SkillMetadata {
            name: dir_name.to_string(),
            description: String::new(),
            ..Default::default()
        };
        return SkillEntry {
            metadata,
            parameters: Vec::new(),
            returns: Vec::new(),
            body: String::new(),
            parse_status: ParseStatus::Error("empty content".to_string()),
            source_path: std::path::PathBuf::new(),
            last_modified: std::time::SystemTime::UNIX_EPOCH,
        };
    }

    let mut issues: Vec<String> = Vec::new();

    // Phase 1: Frontmatter extraction
    let (yaml_str, body) = extract_frontmatter(content);

    // Phase 2: Frontmatter parsing
    let metadata = parse_frontmatter(&yaml_str, &body, dir_name, &mut issues);

    // Phase 3: Section splitting
    let sections = split_sections(&body, &mut issues);

    // Phase 4: Structured extraction
    let parameters = parse_parameters(sections.get("Parameters"), &mut issues);
    let returns = parse_returns(sections.get("Returns"), &mut issues);

    // Determine parse status
    let parse_status = if issues.is_empty() {
        ParseStatus::Ok
    } else if issues.iter().any(|i| i.starts_with("invalid YAML")) {
        ParseStatus::Error(issues.join("; "))
    } else {
        ParseStatus::Degraded(issues.join("; "))
    };

    SkillEntry {
        metadata,
        parameters,
        returns,
        body,
        parse_status,
        source_path: std::path::PathBuf::new(),
        last_modified: std::time::SystemTime::UNIX_EPOCH,
    }
}

/// Parse a SKILL.md file from a filesystem path.
pub fn parse_skill_file(path: &Path) -> Result<SkillEntry, ParseError> {
    parse_skill_file_with_limit(path, crate::DEFAULT_MAX_SKILL_SIZE)
}

/// Parse from file with explicit size limit.
pub fn parse_skill_file_with_limit(path: &Path, max_size: usize) -> Result<SkillEntry, ParseError> {
    parse_open_skill_file(path, std::fs::File::open(path)?, max_size)
}

/// Parse a managed manifest from its selected source or snapshot.
pub fn parse_managed_manifest(
    root: &Path,
    path: &Path,
    max_size: usize,
) -> Result<SkillEntry, ParseError> {
    parse_open_skill_file(
        path,
        crate::backing::BackingPath::new(root, path).open_regular_file()?,
        max_size,
    )
}

fn parse_open_skill_file(
    path: &Path,
    file: std::fs::File,
    max_size: usize,
) -> Result<SkillEntry, ParseError> {
    let file_meta = file.metadata()?;
    let size = file_meta.len() as usize;
    if size > max_size {
        return Err(ParseError::FileTooLarge {
            size,
            max: max_size,
        });
    }

    // Metadata is only a snapshot: an editor can grow the skill before the
    // read. Bound the same handle's bytes before decoding or parsing them.
    let mut bytes = Vec::new();
    file.take((max_size as u64).saturating_add(1))
        .read_to_end(&mut bytes)?;
    if bytes.len() > max_size {
        return Err(ParseError::FileTooLarge {
            size: bytes.len(),
            max: max_size,
        });
    }
    let content = String::from_utf8(bytes)
        .map_err(|error| std::io::Error::new(std::io::ErrorKind::InvalidData, error))?;
    let dir_name = path
        .parent()
        .and_then(|p| p.file_name())
        .and_then(|n| n.to_str())
        .unwrap_or("unknown");

    let mut entry = parse_skill_md(&content, dir_name);
    entry.source_path = path.to_path_buf();
    entry.last_modified = file_meta
        .modified()
        .unwrap_or(std::time::SystemTime::UNIX_EPOCH);

    Ok(entry)
}

// ---------------------------------------------------------------------------
// Phase 1: Frontmatter Extraction
// ---------------------------------------------------------------------------

fn extract_frontmatter(content: &str) -> (String, String) {
    // The opening fence must be the entire first line: `---` plus at most
    // trailing whitespace (a `\r` from CRLF files, or spaces an editor
    // left behind). A longer dash run (`----`, `-----`) is a Markdown
    // thematic break and `---text` is ordinary content — neither opens
    // frontmatter. This mirrors the sec-core scanner's
    // `line.trim() == "---"` rule so both components agree on what a
    // fence is; the previous prefix match treated a file opening with a
    // thematic break as frontmatter and silently dropped everything
    // between it and the next `---`-prefixed line out of the body.
    let (first_line, rest) = match content.split_once('\n') {
        Some((first, rest)) => (first, rest),
        None => (content, ""),
    };
    if first_line.trim_end() != "---" {
        return (String::new(), content.to_string());
    }

    // Find the first line of `rest` that closes the frontmatter: a run of
    // three or more dashes and nothing else (trailing whitespace
    // tolerated, leading whitespace not — an indented `---` is content).
    // The exact `---` closer is the canonical form; a longer all-dash run
    // (`----`, `-----` — a Markdown thematic break) also closes when the
    // opener was an exact `---`, which legacy authors used and which the
    // exact-line rule silently degraded (the yaml block fell into the
    // body and the first-paragraph description fallback smeared it into
    // the served description). A line that merely *starts* with dashes
    // (`---text`) is content and never closes — that is the mid-line leak
    // the exact-line rule fixed, and an all-dash run can never leak one.
    let mut offset = 0usize;
    for line in rest.split_inclusive('\n') {
        let bare = line.strip_suffix('\n').unwrap_or(line);
        let trimmed = bare.trim_end();
        if trimmed.len() >= 3 && trimmed.chars().all(|c| c == '-') {
            // yaml spans from the start of `rest` to this line, minus the
            // newline that terminates the last yaml line (byte-compatible
            // with the previous `after_open[len..close_pos]` region).
            let yaml = rest[..offset]
                .strip_suffix('\n')
                .map(|s| s.strip_suffix('\r').unwrap_or(s))
                .unwrap_or(&rest[..offset])
                .to_string();
            // The body starts after the closer line's own newline; when
            // the closer is the last line there is no body.
            return (yaml, rest[offset + line.len()..].to_string());
        }
        offset += line.len();
    }

    // No closing fence: treat the entire content as body, a bare opener
    // included (`"---"`, `"--- \n"`, `"---\r\n"` — the pre-rewrite code's
    // `after_open.ends_with("---")` arm never matched an empty remainder,
    // so these inputs always fell through to whole-content). The sec-core
    // scanner reports this shape as an unclosed-fence finding; skillfs
    // degrades to "missing frontmatter".
    (String::new(), content.to_string())
}

// ---------------------------------------------------------------------------
// Phase 2: Frontmatter Parsing
// ---------------------------------------------------------------------------

fn parse_frontmatter(
    yaml_str: &str,
    body: &str,
    dir_name: &str,
    issues: &mut Vec<String>,
) -> SkillMetadata {
    if yaml_str.trim().is_empty() {
        if !dir_name.is_empty() {
            issues.push("missing frontmatter".to_string());
        }
        let desc = extract_first_paragraph(body);
        return SkillMetadata {
            name: dir_name.to_string(),
            description: desc,
            ..Default::default()
        };
    }

    match serde_yaml::from_str::<SkillMetadata>(yaml_str) {
        Ok(mut meta) => {
            // Name fallback - if name is missing in YAML, it will be empty string
            if meta.name.is_empty() {
                meta.name = dir_name.to_string();
                issues.push("missing name field in frontmatter".to_string());
            }
            // Name validation
            validate_name(&meta.name, issues);
            // Description fallback
            if meta.description.trim().is_empty() {
                meta.description = extract_first_paragraph(body);
                issues.push("missing description".to_string());
            }
            meta
        }
        Err(e) => {
            issues.push(format!("invalid YAML: {e}"));
            let desc = extract_first_paragraph(body);
            SkillMetadata {
                name: dir_name.to_string(),
                description: desc,
                ..Default::default()
            }
        }
    }
}

pub(crate) fn validate_name(name: &str, issues: &mut Vec<String>) {
    if name.chars().count() > 64 {
        issues.push("name too long (max 64 chars)".to_string());
    }
    if !is_kebab_case(name) {
        issues.push("name not kebab-case".to_string());
    }
}

/// Non-empty kebab-case identifier (`[a-z0-9-]`, no leading/trailing
/// hyphen). Length is enforced separately by [`validate_name`]; this is
/// the single grammar definition, shared with the store's
/// directory-name adoption check.
pub(crate) fn is_kebab_case(name: &str) -> bool {
    !name.is_empty()
        && name
            .chars()
            .all(|c| c.is_ascii_lowercase() || c.is_ascii_digit() || c == '-')
        && !name.starts_with('-')
        && !name.ends_with('-')
}

/// CommonMark ATX heading: at most three spaces of indentation, then
/// 1–6 `#`s, followed by a space/tab or the end of the line. Anything
/// else that merely starts with `#` — `#hashtag`, seven or more `#`s, or
/// a deeper-indented line — is ordinary content, not a heading.
fn atx_heading_level(line: &str) -> Option<usize> {
    let indent = line.len() - line.trim_start_matches(' ').len();
    if indent > 3 {
        return None;
    }
    let rest = &line[indent..];
    let hashes = rest.chars().take_while(|c| *c == '#').count();
    if hashes == 0 || hashes > 6 {
        return None;
    }
    match rest[hashes..].chars().next() {
        None | Some(' ' | '\t') => Some(hashes),
        Some(_) => None,
    }
}

fn is_atx_heading(line: &str) -> bool {
    atx_heading_level(line).is_some()
}

/// One `##` section heading: the same CommonMark shape [`is_atx_heading`]
/// accepts (at most three spaces of indentation, then the hashes, then a
/// space or tab), restricted to exactly two hashes. `## Parameters` and its
/// tab-separated or up-to-three-spaces-indented spellings must all open the
/// section, or the contract bullets under a heading the parser itself
/// recognizes would silently vanish from structured extraction.
fn section_heading(line: &str) -> Option<&str> {
    let indent = line.len() - line.trim_start_matches(' ').len();
    if indent > 3 {
        return None;
    }
    let rest = &line[indent..];
    let title = rest.strip_prefix("##")?;
    let separator = title.chars().next()?;
    if separator != ' ' && separator != '\t' {
        return None;
    }
    // A closing hash sequence needs a space/tab on either side (or EOL).
    let title = title.trim_end_matches([' ', '\t']);
    let without_hashes = title.trim_end_matches('#');
    let title = if without_hashes.ends_with([' ', '\t']) {
        without_hashes
    } else {
        title
    };
    Some(title.trim())
}

fn extract_first_paragraph(body: &str) -> String {
    // Take the first non-empty paragraph. A paragraph ends at a blank
    // line or at a following CommonMark ATX heading; `lines()` strips the
    // terminator of either convention, so a CRLF file yields the same
    // paragraph as an LF one. Leading heading lines are skipped before the
    // paragraph starts, otherwise a document whose body begins with a
    // title plus a subtitle reports the subtitle's markup ("## Subtitle")
    // as the description. The heading check runs on the raw line, before
    // any trim discards indentation, so `#`-led ordinary text keeps its
    // place as the description.
    let mut paragraph = String::new();
    for line in body.lines() {
        if is_atx_heading(line) {
            if paragraph.is_empty() {
                continue;
            }
            break;
        }
        let line = line.trim();
        if line.is_empty() {
            if !paragraph.is_empty() {
                break;
            }
            continue;
        }
        if !paragraph.is_empty() {
            paragraph.push(' ');
        }
        paragraph.push_str(line);
    }
    paragraph
}

// ---------------------------------------------------------------------------
// Phase 3: Section Splitting
// ---------------------------------------------------------------------------

#[derive(Clone, Copy)]
struct Fence {
    marker: char,
    len: usize,
    container_indent: usize,
}

fn split_sections(
    body: &str,
    issues: &mut Vec<String>,
) -> std::collections::HashMap<String, String> {
    let mut sections = std::collections::HashMap::new();
    let mut current_name: Option<String> = None;
    let mut current_content = String::new();
    let mut open_fence: Option<Fence> = None;
    let mut open_comment: Option<usize> = None;
    let mut list_indents: Vec<usize> = Vec::new();
    let mut in_paragraph = false;

    for line in body.lines() {
        let (indent, trimmed) = split_leading_indent(line);

        if let Some(fence) = open_fence {
            if !trimmed.is_empty() && indent < fence.container_indent {
                // The end of the list item closes its fence before this line.
                open_fence = None;
            } else {
                if is_closing_fence(indent, trimmed, fence) {
                    open_fence = None;
                }
                continue;
            }
        }

        if let Some(container_indent) = open_comment {
            if !trimmed.is_empty() && indent < container_indent {
                // Leaving a list item also ends its HTML comment block.
                open_comment = None;
            } else {
                if trimmed.contains("-->") {
                    open_comment = None;
                }
                continue;
            }
        }

        if trimmed.is_empty() {
            in_paragraph = false;
            if current_name.is_some() {
                current_content.push_str(line);
                current_content.push('\n');
            }
            continue;
        }

        let continuing_paragraph = in_paragraph;
        while list_indents.last().is_some_and(|&col| indent < col) {
            list_indents.pop();
            in_paragraph = false;
        }
        let mut container_indent = list_indents.last().copied().unwrap_or(0);

        // Indented code cannot interrupt a paragraph, including a lazy
        // continuation that dedents from a nested list item.
        if !continuing_paragraph && indent >= container_indent.saturating_add(4) {
            continue;
        }

        if indent <= container_indent.saturating_add(3) {
            if let Some((marker, len)) = fence_open(trimmed) {
                open_fence = Some(Fence {
                    marker,
                    len,
                    container_indent,
                });
                in_paragraph = false;
                continue;
            }
            if trimmed.starts_with("<!--") {
                open_comment = (!trimmed.contains("-->")).then_some(container_indent);
                in_paragraph = false;
                continue;
            }
        }

        if let Some(heading) = section_heading(line) {
            if list_indents.is_empty() || CONTRACT_SECTIONS.contains(&heading) {
                if let Some(name) = current_name.take() {
                    record_section(&mut sections, name, current_content, issues);
                }
                current_name = Some(heading.to_string());
                current_content = String::new();
                in_paragraph = false;
                continue;
            }
        } else if list_indents.is_empty() && atx_heading_level(line).is_some_and(|level| level <= 2)
        {
            // An H1 or bare H2 outside list items ends the active H2 section;
            // headings indented inside a list item belong to that item.
            if let Some(name) = current_name.take() {
                record_section(&mut sections, name, current_content, issues);
                current_content = String::new();
            }
            in_paragraph = false;
            continue;
        }

        // List container updating & in_paragraph tracking
        let bytes = line.as_bytes();
        let mut idx = 0usize;
        while idx < bytes.len() && matches!(bytes[idx], b' ' | b'\t') {
            idx += 1;
        }
        let mut col = indent;
        let mut pushed_any = false;
        while col <= container_indent.saturating_add(3) {
            let Some((next_idx, next_col, content_col, has_content)) = parse_list_marker(
                bytes,
                idx,
                col,
                if pushed_any { false } else { in_paragraph },
            ) else {
                break;
            };
            list_indents.push(content_col);
            container_indent = content_col;
            idx = next_idx;
            col = next_col;
            in_paragraph = has_content;
            pushed_any = true;
        }

        if pushed_any && col <= container_indent.saturating_add(3) {
            if let Some((marker, len)) = fence_open(&line[idx..]) {
                open_fence = Some(Fence {
                    marker,
                    len,
                    container_indent,
                });
                in_paragraph = false;
                continue;
            }
            if line[idx..].starts_with("<!--") {
                open_comment = (!line[idx..].contains("-->")).then_some(container_indent);
                in_paragraph = false;
                continue;
            }
        }

        if !pushed_any {
            in_paragraph = !(indent <= container_indent.saturating_add(3)
                && (is_thematic_break(trimmed) || atx_heading_level(trimmed).is_some()));
        }

        if current_name.is_some() {
            current_content.push_str(line);
            current_content.push('\n');
        }
    }

    if let Some(name) = current_name {
        record_section(&mut sections, name, current_content, issues);
    }

    sections
}

fn split_leading_indent(line: &str) -> (usize, &str) {
    let mut col = 0usize;
    let mut idx = 0usize;
    for b in line.bytes() {
        match b {
            b' ' => col += 1,
            b'\t' => col = (col / 4 + 1) * 4,
            _ => break,
        }
        idx += 1;
    }
    (col, &line[idx..])
}

fn is_thematic_break_bytes(rest: &[u8], marker: u8) -> bool {
    let mut count = 0usize;
    for &b in rest {
        if b == marker {
            count += 1;
        } else if !matches!(b, b' ' | b'\t') {
            return false;
        }
    }
    count >= 3
}

fn is_thematic_break(trimmed: &str) -> bool {
    let marker = match trimmed.chars().next() {
        Some(c @ ('-' | '_' | '*')) => c,
        _ => return false,
    };
    let mut count = 0usize;
    for c in trimmed.chars() {
        if c == marker {
            count += 1;
        } else if c != ' ' && c != '\t' {
            return false;
        }
    }
    count >= 3
}

fn parse_list_marker(
    bytes: &[u8],
    mut idx: usize,
    mut col: usize,
    in_paragraph: bool,
) -> Option<(usize, usize, usize, bool)> {
    let rest = &bytes[idx..];
    let first = *rest.first()?;
    let (marker_len, is_ordered, start_num) = if matches!(first, b'-' | b'*' | b'+') {
        if matches!(first, b'-' | b'*') && is_thematic_break_bytes(rest, first) {
            return None;
        }
        (1, false, 0)
    } else if first.is_ascii_digit() {
        let digits = rest.iter().take_while(|b| b.is_ascii_digit()).count();
        if !(1..=9).contains(&digits) {
            return None;
        }
        if !matches!(rest.get(digits), Some(b'.' | b')')) {
            return None;
        }
        let num: usize = std::str::from_utf8(&rest[..digits]).ok()?.parse().ok()?;
        (digits + 1, true, num)
    } else {
        return None;
    };

    idx += marker_len;
    col += marker_len;
    let has_content = if idx == bytes.len() {
        false
    } else if matches!(bytes[idx], b' ' | b'\t') {
        bytes[idx..].iter().any(|&b| b != b' ' && b != b'\t')
    } else {
        return None;
    };

    if in_paragraph {
        if !has_content {
            return None;
        }
        if is_ordered && start_num != 1 {
            return None;
        }
    }

    let after_col = col;
    while idx < bytes.len() {
        match bytes[idx] {
            b' ' => col += 1,
            b'\t' => col = (col / 4 + 1) * 4,
            _ => break,
        }
        idx += 1;
    }
    let ws_cols = col - after_col;
    let content_col = if !has_content || ws_cols >= 5 {
        after_col + 1
    } else {
        col
    };
    Some((idx, col, content_col, has_content))
}

/// Opening fence of a markdown code block: three or more backticks or
/// tildes, optionally followed by an info string. Returns the fence
/// character and length so the matching closing fence can be recognized.
/// Per CommonMark the info string of a backtick fence may not contain
/// a backtick — such a line is inline code, not a fence — while a tilde
/// fence's info string may.
fn fence_open(trimmed: &str) -> Option<(char, usize)> {
    let fence_char = trimmed.chars().next()?;
    if fence_char != '`' && fence_char != '~' {
        return None;
    }
    let fence_len = trimmed.chars().take_while(|c| *c == fence_char).count();
    if fence_len < 3 {
        return None;
    }
    if fence_char == '`' && trimmed[fence_len..].contains('`') {
        return None;
    }
    Some((fence_char, fence_len))
}

/// Closing fence: indented by at most three spaces relative to container,
/// the same character repeated at least as many times as the opening fence,
/// followed only by whitespace (CommonMark).
fn is_closing_fence(indent: usize, trimmed: &str, fence: Fence) -> bool {
    if indent > fence.container_indent.saturating_add(3) {
        return false;
    }
    let count = trimmed.chars().take_while(|c| *c == fence.marker).count();
    count >= fence.len && trimmed[count..].trim().is_empty()
}

/// Section names that feed structured extraction. Only these form the
/// skill's contract; only they are checked for duplication.
const CONTRACT_SECTIONS: [&str; 2] = ["Parameters", "Returns"];

/// Insert one section, appending in encounter order when the heading
/// repeats. Only a repeated contract heading (`Parameters` / `Returns`)
/// is flagged as a parse issue (degrading the entry): structured
/// extraction consumes just those names, while a same-name H2 under a
/// different H1 parent is a layout real skills already use, not a
/// contract violation. The earlier content is always kept, so nothing
/// the author wrote is silently dropped.
fn record_section(
    sections: &mut std::collections::HashMap<String, String>,
    name: String,
    content: String,
    issues: &mut Vec<String>,
) {
    let content = content.trim().to_string();
    match sections.get_mut(&name) {
        Some(existing) => {
            if CONTRACT_SECTIONS.contains(&name.as_str()) {
                issues.push(format!("duplicate section heading: {name}"));
            }
            existing.push('\n');
            existing.push_str(&content);
        }
        None => {
            sections.insert(name, content);
        }
    }
}

// ---------------------------------------------------------------------------
// Phase 4: Structured Extraction
// ---------------------------------------------------------------------------

fn parse_parameters(section: Option<&String>, issues: &mut Vec<String>) -> Vec<Parameter> {
    let section = match section {
        Some(s) => s,
        None => return Vec::new(),
    };
    parse_typed_list(section, issues)
}

fn parse_returns(section: Option<&String>, issues: &mut Vec<String>) -> Vec<ReturnField> {
    let section = match section {
        Some(s) => s,
        None => return Vec::new(),
    };

    let params = parse_typed_list(section, issues);
    params
        .into_iter()
        .map(|p| ReturnField {
            name: p.name,
            field_type: p.param_type,
            description: p.description,
        })
        .collect()
}

/// `- \`name\` (type, required|optional): description`. Compiled once:
/// SKILL.md re-parses run on every FUSE write event (sync worker) and on
/// every store refresh, so per-call compilation is wasted work.
///
/// Names are kebab-case per `validate_name` (`[a-z0-9-]`), so the name group
/// admits hyphens (`max-results`); `\w+` alone would flag those lines as
/// malformed and drop the parameter.
static TYPED_LIST_RE: LazyLock<Regex> = LazyLock::new(|| {
    // Static literal pattern; compilation cannot fail at runtime.
    Regex::new(r"^-\s+`([\w-]+)`\s+\((\w+)(?:,\s*(required|optional))?\):\s*(.*)$")
        .expect("static literal pattern")
});

/// Parse lines like: - `name` (type, required|optional): description
fn parse_typed_list(section: &str, issues: &mut Vec<String>) -> Vec<Parameter> {
    let re = &*TYPED_LIST_RE;

    let mut result = Vec::new();
    let mut seen: std::collections::HashSet<String> = std::collections::HashSet::new();
    for line in section.lines() {
        let trimmed = line.trim();
        if !trimmed.starts_with("- ") {
            continue;
        }
        if let Some(caps) = re.captures(trimmed) {
            let name = caps[1].to_string();
            let type_str = &caps[2];
            let required_str = caps.get(3).map(|m| m.as_str());
            let desc = caps[4].trim().to_string();

            match ParamType::from_str_opt(type_str) {
                Some(param_type) => {
                    let required = required_str == Some("required");
                    if !seen.insert(name.clone()) {
                        issues.push(format!("duplicate parameter name: {name}"));
                    }
                    result.push(Parameter {
                        name,
                        param_type,
                        required,
                        description: desc,
                    });
                }
                None => {
                    issues.push(format!("unknown parameter type: {type_str}"));
                }
            }
        } else if trimmed.starts_with("- `") || trimmed.starts_with("- ") {
            // Any line starting with "- " that didn't match the pattern is malformed
            issues.push(format!("malformed parameter line: {trimmed}"));
        }
        // Other lines are silently skipped (free-form content)
    }
    result
}
#[cfg(test)]
mod tests {
    use super::*;

    // -----------------------------------------------------------------------
    // Basic Parsing Tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_parse_full_valid() {
        let content = r#"---
name: web-search
description: Search the web for current information on any topic
version: 1.2.0
tags:
  - search
  - web
  - information
enabled: true
---

# Web Search

Search the web for current information using multiple search engines.

## Parameters

- `query` (string, required): The search query
- `count` (integer, optional): Maximum number of results to return

## Returns

- `results` (array, required): List of search result objects
"#;

        let entry = parse_skill_md(content, "web-search");

        assert_eq!(entry.metadata.name, "web-search");
        assert_eq!(
            entry.metadata.description,
            "Search the web for current information on any topic"
        );
        assert_eq!(entry.metadata.version, "1.2.0");
        assert_eq!(entry.metadata.tags, vec!["search", "web", "information"]);
        assert!(entry.metadata.enabled);
        assert_eq!(entry.parameters.len(), 2);
        assert_eq!(entry.returns.len(), 1);
        assert!(entry.parse_status.is_ok());
    }

    #[test]
    fn test_parse_minimal_valid() {
        let content = r#"---
name: hello-world
description: A minimal skill that greets the user
---

Say hello to the world.
"#;

        let entry = parse_skill_md(content, "hello-world");

        assert_eq!(entry.metadata.name, "hello-world");
        assert_eq!(
            entry.metadata.description,
            "A minimal skill that greets the user"
        );
        assert_eq!(entry.metadata.version, "0.0.0"); // default
        assert!(entry.metadata.tags.is_empty()); // default
        assert!(entry.metadata.enabled); // default
        assert!(entry.parameters.is_empty());
        assert!(entry.returns.is_empty());
        assert!(entry.parse_status.is_ok());
    }

    #[test]
    fn test_validate_name_counts_characters_not_utf8_bytes() {
        let mut issues = Vec::new();
        validate_name(&"技".repeat(64), &mut issues);

        assert!(
            !issues
                .iter()
                .any(|issue| issue == "name too long (max 64 chars)")
        );
        assert!(issues.iter().any(|issue| issue == "name not kebab-case"));

        let mut over_limit_issues = Vec::new();
        validate_name(&"技".repeat(65), &mut over_limit_issues);

        assert!(
            over_limit_issues
                .iter()
                .any(|issue| issue == "name too long (max 64 chars)")
        );
    }

    // -----------------------------------------------------------------------
    // Edge Case Tests - Frontmatter
    // -----------------------------------------------------------------------

    #[test]
    fn test_parse_no_frontmatter() {
        let content = r#"# Web Search

Search the web for current information.
"#;

        let entry = parse_skill_md(content, "web-search");

        assert_eq!(entry.metadata.name, "web-search"); // from dir_name
        assert!(entry.parse_status.is_degraded());
    }

    #[test]
    fn test_parse_bom_prefixed_frontmatter() {
        let content =
            "\u{feff}---\nname: web-search\ndescription: Search the web\n---\n\n# Web Search\n";

        let entry = parse_skill_md(content, "fallback-dir");

        assert_eq!(
            entry.metadata.name, "web-search",
            "frontmatter after a BOM must be honored, not discarded"
        );
        assert_eq!(entry.metadata.description, "Search the web");
        assert!(
            entry.parse_status.is_ok(),
            "BOM-prefixed skill must parse cleanly, got {:?}",
            entry.parse_status
        );
    }

    #[test]
    fn test_parse_empty_frontmatter() {
        let content = r#"---
---

# Web Search

Search the web.
"#;

        let entry = parse_skill_md(content, "web-search");

        assert_eq!(entry.metadata.name, "web-search"); // from dir_name
        assert!(entry.parse_status.is_degraded());
    }

    #[test]
    fn whitespace_only_frontmatter_is_missing_not_invalid() {
        // A blank line that keeps a stray space or tab is the same shape as
        // an exactly empty block: missing frontmatter (degraded), never an
        // invalid-YAML error that aborts validate and mounts.
        for yaml in [" ", "\t", "  "] {
            let content = format!("---\n{yaml}\n---\nBody\n");
            let entry = parse_skill_md(&content, "demo");
            assert!(
                !entry.parse_status.is_error(),
                "whitespace-only frontmatter {:?} must not be invalid YAML: {:?}",
                yaml,
                entry.parse_status
            );
            assert!(
                entry.parse_status.is_degraded(),
                "whitespace-only frontmatter {:?} must degrade like an empty block: {:?}",
                yaml,
                entry.parse_status
            );
            assert!(
                format!("{:?}", entry.parse_status).contains("missing frontmatter"),
                "whitespace-only frontmatter {:?} must report missing frontmatter: {:?}",
                yaml,
                entry.parse_status
            );
        }
    }

    #[test]
    fn test_parse_empty_frontmatter_does_not_leak_fences() {
        let content = "---\n---\n\n# Web Search\n\nSearch the web.\n";

        let entry = parse_skill_md(content, "web-search");

        assert!(
            !entry.body.contains("---"),
            "frontmatter fences must not leak into the body: {:?}",
            entry.body
        );
        assert_eq!(entry.metadata.description, "Search the web.");
        assert!(entry.parse_status.is_degraded()); // still missing frontmatter
    }

    #[test]
    fn test_parse_non_ascii_after_frontmatter_opener() {
        // `---é` is not a fence line under the exact-line rule (mirroring
        // the sec-core scanner's `line.trim() == "---"`), so the whole
        // file is ordinary content: the body keeps every line instead of
        // being truncated after the `---`-prefixed one. The rewrite uses
        // no fixed-index byte slicing (split_once / split_inclusive /
        // strip_suffix are char-boundary safe), so multi-byte characters
        // right after a dash run cannot panic.
        let content = "---é\n---\nbody";

        let entry = parse_skill_md(content, "demo");

        assert_eq!(entry.metadata.name, "demo");
        assert_eq!(entry.body, "---é\n---\nbody");
        assert!(entry.parse_status.is_degraded()); // no usable frontmatter
    }

    #[test]
    fn test_parse_crlf_frontmatter_metadata_extracted() {
        // Regression: strip_prefix('\n') after the opening fence returned
        // None for CRLF files, emptying the whole YAML so a valid skill
        // degraded to directory-name metadata (worked at merge-base).
        let content = "---\r\nname: web-search\r\ndescription: Search the web\r\n---\r\nBody\r\n";

        let entry = parse_skill_md(content, "dir-name");

        assert_eq!(entry.metadata.name, "web-search");
        assert_eq!(entry.metadata.description, "Search the web");
        assert!(!entry.body.contains("---"));
        assert!(entry.parse_status.is_ok());
    }

    #[test]
    fn test_parse_thematic_break_closes_exact_opener() {
        // A longer all-dash run (`----`, `-----`) is a valid Markdown
        // thematic break, and legacy authors closed frontmatter with it.
        // The exact-closer rule silently degraded those files into the
        // body (the yaml block then smeared into the description
        // fallback), so the closer accepts any all-dash run of >= 3
        // dashes — while the opener stays exact and a `---text` line
        // still never closes.
        let content = "---\nname: legacy\ndescription: ok\n----\nBody.\n";
        let entry = parse_skill_md(content, "dir-name");
        assert_eq!(entry.metadata.name, "legacy");
        assert_eq!(entry.metadata.description, "ok");
        assert_eq!(entry.body, "Body.\n");
        assert!(entry.parse_status.is_ok());

        // Five dashes with CRLF and a trailing space behave the same.
        let crlf = "---\r\nname: five\r\ndescription: ok\r\n----- \r\nBody\r\n";
        let entry = parse_skill_md(crlf, "dir-name");
        assert_eq!(entry.metadata.description, "ok");
        assert_eq!(entry.body, "Body\r\n");
        assert!(entry.parse_status.is_ok());

        // A thematic-break OPENER still never opens frontmatter (the
        // yaml inside the body is not honored).
        let opener = parse_skill_md("----\n---\nname: never\n---\nBody\n", "dir-name");
        assert!(opener.parse_status.is_degraded());
        assert_ne!(opener.metadata.name, "never");

        // `---text` is content, not a closer: bare-opener shape.
        let text = parse_skill_md("---\nname: x\n---text\nBody\n", "dir-name");
        assert!(text.parse_status.is_degraded());
        assert_ne!(text.metadata.name, "x");
    }

    #[test]
    fn test_parse_crlf_empty_frontmatter_does_not_leak_fences() {
        let content = "---\r\n---\r\nBody";

        let entry = parse_skill_md(content, "web-search");

        assert!(
            !entry.body.contains("---"),
            "frontmatter fences must not leak into the body: {:?}",
            entry.body
        );
        assert_eq!(entry.body, "Body");
        assert_eq!(entry.metadata.name, "web-search"); // from dir_name
        assert!(entry.parse_status.is_degraded()); // still missing frontmatter
    }

    #[test]
    fn test_parse_crlf_description_stops_at_the_blank_line() {
        // Regression: the paragraph fallback split on "\n\n", which never
        // matches CRLF text, so a Windows-authored skill without a
        // frontmatter description got its whole body back as the
        // description instead of the first paragraph.
        let content = "---\r\nname: web-search\r\n---\r\n# Web Search\r\n\r\nSearch the web for dogs.\r\n\r\nMore content here.\r\n";

        let entry = parse_skill_md(content, "web-search");

        assert_eq!(
            entry.metadata.description, "Search the web for dogs.",
            "CRLF paragraph must end at the blank line"
        );
        assert!(entry.parse_status.is_degraded()); // still missing description

        // The LF twin defines the contract: the same first paragraph.
        let lf = "---\nname: web-search\n---\n# Web Search\n\nSearch the web for dogs.\n\nMore content here.\n";
        assert_eq!(
            parse_skill_md(lf, "web-search").metadata.description,
            entry.metadata.description
        );
    }

    #[test]
    fn test_parse_crlf_without_frontmatter_uses_the_first_paragraph() {
        // The no-frontmatter fallback takes the same description path.
        let content = "# Web Search\r\n\r\nSearch the web for dogs.\r\n\r\nMore content here.\r\n";

        let entry = parse_skill_md(content, "web-search");

        assert_eq!(entry.metadata.description, "Search the web for dogs.");
        assert!(entry.parse_status.is_degraded()); // missing frontmatter
    }

    #[test]
    fn test_parse_description_stops_before_following_atx_heading() {
        let content = "---\nname: test\n---\n# Title\nDoes a thing.\n## Parameters\n- `x` (string, required): Input\n";
        let entry = parse_skill_md(content, "test");
        assert_eq!(entry.metadata.description, "Does a thing.");
        assert_eq!(entry.parameters.len(), 1);

        let indented = "Does a thing.\n  ## Next\nBody.\n";
        assert_eq!(extract_first_paragraph(indented), "Does a thing.");

        let non_heading = "Covers #hashtag\n    # not a heading\n";
        assert_eq!(
            extract_first_paragraph(non_heading),
            "Covers #hashtag # not a heading"
        );
    }

    #[test]
    fn test_parse_invalid_yaml() {
        let content = r#"---
name: test
description: : invalid yaml here
---

Body.
"#;

        let entry = parse_skill_md(content, "test");

        assert_eq!(entry.metadata.name, "test"); // from dir_name
        assert!(entry.parse_status.is_error());
    }

    #[test]
    fn test_parse_missing_name() {
        let content = r#"---
description: A skill without a name
---

Body.
"#;

        let entry = parse_skill_md(content, "fallback-name");

        assert_eq!(entry.metadata.name, "fallback-name"); // from dir_name
        assert!(entry.parse_status.is_degraded());
    }

    #[test]
    fn test_parse_missing_description() {
        let content = r#"---
name: test-skill
---

This is the first paragraph that should be used as description.

More content here.
"#;

        let entry = parse_skill_md(content, "test-skill");

        assert_eq!(entry.metadata.name, "test-skill");
        // Description should be extracted from first paragraph
        assert!(!entry.metadata.description.is_empty());
        assert!(entry.parse_status.is_degraded());
    }

    #[test]
    fn test_parse_empty_content() {
        let content = "";

        let entry = parse_skill_md(content, "empty-skill");

        assert_eq!(entry.metadata.name, "empty-skill");
        assert!(entry.parse_status.is_error());
    }

    // -----------------------------------------------------------------------
    // Parameter Parsing Tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_parse_parameters_valid() {
        let content = r#"---
name: test
description: Test skill
---

## Parameters

- `query` (string, required): The search query
- `count` (integer, optional): Number of results
- `enabled` (boolean, required): Whether to enable
"#;

        let entry = parse_skill_md(content, "test");

        assert_eq!(entry.parameters.len(), 3);
        assert_eq!(entry.parameters[0].name, "query");
        assert_eq!(entry.parameters[0].param_type, ParamType::String);
        assert!(entry.parameters[0].required);
        assert_eq!(entry.parameters[1].name, "count");
        assert_eq!(entry.parameters[1].param_type, ParamType::Integer);
        assert!(!entry.parameters[1].required);
    }

    #[test]
    fn test_parse_parameters_mixed() {
        let content = r#"---
name: test
description: Test skill
---

## Parameters

- `valid` (string, required): A valid parameter
- invalid line without proper format
- `another` (integer, optional): Another valid one
"#;

        let entry = parse_skill_md(content, "test");

        assert_eq!(entry.parameters.len(), 2); // only valid ones
        assert!(entry.parse_status.is_degraded());
    }

    #[test]
    fn test_parse_parameters_missing_section() {
        let content = r#"---
name: test
description: Test skill without parameters
---

Just body content.
"#;

        let entry = parse_skill_md(content, "test");

        assert!(entry.parameters.is_empty());
        assert!(entry.parse_status.is_ok());
    }

    #[test]
    fn test_parse_parameters_type_unknown() {
        let content = r#"---
name: test
description: Test skill
---

## Parameters

- `valid` (string, required): Valid param
- `unknown` (unknowntype, optional): Unknown type
"#;

        let entry = parse_skill_md(content, "test");

        // Unknown type param should be skipped
        assert_eq!(entry.parameters.len(), 1);
        assert_eq!(entry.parameters[0].name, "valid");
        assert!(entry.parse_status.is_degraded());
    }

    #[test]
    fn test_parse_parameters_kebab_case_names() {
        let content = r#"---
name: test
description: Test skill
---

## Parameters

- `max-results` (integer, optional): Cap on results
- `dry-run` (boolean, required): Run without side effects
"#;

        let entry = parse_skill_md(content, "test");

        // kebab-case is the naming convention validate_name enforces; such
        // parameters must parse instead of being flagged malformed.
        assert_eq!(entry.parameters.len(), 2);
        assert_eq!(entry.parameters[0].name, "max-results");
        assert_eq!(entry.parameters[1].name, "dry-run");
        assert!(entry.parse_status.is_ok());
    }

    #[test]
    fn test_parse_parameters_duplicate_name_is_degraded() {
        let content = r#"---
name: test
description: Test skill
---

## Parameters

- `query` (string, required): The search query
- `query` (boolean, optional): A conflicting redefinition
"#;

        let entry = parse_skill_md(content, "test");

        assert_eq!(entry.parameters.len(), 2); // both entries stay visible
        assert!(
            entry.parse_status.is_degraded(),
            "duplicate parameter name must degrade the entry, got {:?}",
            entry.parse_status
        );
        match &entry.parse_status {
            ParseStatus::Degraded(msg) => assert!(
                msg.contains("duplicate parameter name: query"),
                "issue must name the duplicate, got: {msg}"
            ),
            other => panic!("expected degraded status, got {other:?}"),
        }
    }

    #[test]
    fn test_parse_parameters_missing_required_optional() {
        let content = r#"---
name: test
description: Test skill
---

## Parameters

- `param1` (string): No required/optional marker
"#;

        let entry = parse_skill_md(content, "test");

        assert_eq!(entry.parameters.len(), 1);
        assert!(!entry.parameters[0].required); // default to optional
    }

    #[test]
    fn test_parse_tab_and_indented_section_headings_open_sections() {
        // `is_atx_heading` (used for the description fallback) accepts the
        // CommonMark spellings of an ATX heading: up to three spaces of
        // indentation and a tab after the hashes. The section splitter
        // must agree, or the contract bullets under such a heading vanish
        // from structured extraction with `ParseStatus::Ok`.
        let content = "---\nname: test\ndescription: Test skill\n---\n\n##\tParameters\n\n- `query` (string, required): The search query\n\n  ## Returns\n\n- `result` (string, required): The result\n";

        let entry = parse_skill_md(content, "test");

        assert_eq!(
            entry.parameters.len(),
            1,
            "tab-separated heading opens the section"
        );
        assert_eq!(
            entry.parameters[0].name, "query",
            "the bullet under a tab-separated heading is extracted"
        );
        assert_eq!(entry.returns.len(), 1, "indented heading opens the section");
        assert_eq!(entry.returns[0].name, "result");
        assert!(
            entry.parse_status.is_ok(),
            "a well-formed skill stays Ok, got {:?}",
            entry.parse_status
        );

        // Deeper headings (h3+) and four-space indentation stay content.
        let content = "---\nname: test\ndescription: Test skill\n---\n\n### Parameters\n\n- `query` (string, required): The search query\n\n    ## Returns\n\n- `result` (string, required): The result\n";

        let entry = parse_skill_md(content, "test");

        assert!(entry.parameters.is_empty(), "h3 is not a section heading");
        assert!(
            entry.returns.is_empty(),
            "four spaces of indentation is content"
        );
    }

    // -----------------------------------------------------------------------
    // ATX Closing Sequence Tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_closing_hash_headings_extract_contracts() {
        for suffix in [" #", " ##", " ###", "\t##", "  ####### \t"] {
            for prefix in ["## ", " ##\t", "   ## "] {
                let content = format!(
                    "---\nname: test\ndescription: Test skill\n---\n\
                     {prefix}Parameters{suffix}\n\
                     - `query` (string, required): Search query\n\
                     {prefix}Returns{suffix}\n\
                     - `result` (boolean, required): Search result\n"
                );
                for content in [content.clone(), content.replace('\n', "\r\n")] {
                    let entry = parse_skill_md(&content, "test");
                    assert_eq!(entry.parameters.len(), 1, "{content:?}");
                    assert_eq!(entry.parameters[0].name, "query");
                    assert_eq!(entry.parameters[0].param_type, ParamType::String);
                    assert!(entry.parameters[0].required);
                    assert_eq!(entry.returns.len(), 1, "{content:?}");
                    assert_eq!(entry.returns[0].name, "result");
                    assert_eq!(entry.returns[0].field_type, ParamType::Boolean);
                    assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
                }
            }
        }
    }

    #[test]
    fn test_hashes_in_heading_content_are_preserved() {
        for title in [
            "Parameters#",
            "Parameters ### extra",
            "Parameters \\###",
            "Parameters #\\##",
            "Parameters\u{a0}##",
            "Parameters ##\u{a0}",
        ] {
            assert_eq!(section_heading(&format!("## {title}")), Some(title.trim()));
            let content = format!(
                "---\nname: test\ndescription: Test skill\n---\n\
                 ## {title}\n- `query` (string, required): Search query\n"
            );
            let entry = parse_skill_md(&content, "test");
            assert!(entry.parameters.is_empty(), "{title:?}");
            assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        }
        assert_eq!(section_heading("## C# ##"), Some("C#"));
        assert_eq!(section_heading("## ##"), Some(""));
    }

    #[test]
    fn test_closing_hash_headings_preserve_duplicate_contracts() {
        let content = "---\nname: test\ndescription: Test skill\n---\n\
                       ## Parameters\n- `first` (string, required): First\n\
                       ## Parameters ##\n- `second` (string, optional): Second\n\
                       ## Returns ###\n- `first` (string, required): First\n\
                       ## Returns\n- `second` (string, required): Second\n";
        let entry = parse_skill_md(content, "test");
        let parameter_names: Vec<_> = entry.parameters.iter().map(|p| p.name.as_str()).collect();
        let return_names: Vec<_> = entry.returns.iter().map(|p| p.name.as_str()).collect();
        assert_eq!(parameter_names, ["first", "second"]);
        assert_eq!(return_names, ["first", "second"]);
        let ParseStatus::Degraded(issues) = entry.parse_status else {
            panic!("duplicate contract sections must degrade the skill");
        };
        assert!(issues.contains("duplicate section heading: Parameters"));
        assert!(issues.contains("duplicate section heading: Returns"));
    }

    // -----------------------------------------------------------------------
    // Returns Parsing Tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_parse_returns_valid() {
        let content = r#"---
name: test
description: Test skill
---

## Returns

- `result` (string, required): The result
- `count` (integer, required): The count
"#;

        let entry = parse_skill_md(content, "test");

        assert_eq!(entry.returns.len(), 2);
        assert_eq!(entry.returns[0].name, "result");
        assert_eq!(entry.returns[0].field_type, ParamType::String);
    }

    #[test]
    fn test_parse_returns_missing() {
        let content = r#"---
name: test
description: Test skill
---

No returns section here.
"#;

        let entry = parse_skill_md(content, "test");

        assert!(entry.returns.is_empty());
        assert!(entry.parse_status.is_ok());
    }

    #[test]
    fn test_parse_duplicate_parameters_sections_degrade_and_keep_both() {
        let content = r#"---
name: test
description: Test skill
---

## Parameters

- `first` (string, required): From the first section

## Parameters

- `second` (boolean, optional): From the second section
"#;

        let entry = parse_skill_md(content, "test");

        assert!(
            entry.parse_status.is_degraded(),
            "duplicate ## Parameters heading must degrade the entry, got {:?}",
            entry.parse_status
        );
        let names: Vec<&str> = entry.parameters.iter().map(|p| p.name.as_str()).collect();
        assert_eq!(
            names,
            vec!["first", "second"],
            "the first section's parameters must not be silently lost"
        );
    }

    #[test]
    fn test_same_h2_under_different_h1_parents_is_ok() {
        // Same-name H2s scoped under different H1 parents are a normal
        // layout, not a duplicate contract section.
        let content = r#"---
name: agentsight
description: Query the agentsight dashboard
---

# Token query

## Common commands

- `tokens` (string, required): list tokens

# Audit query

## Common commands

- `events` (string, required): list events
"#;

        let entry = parse_skill_md(content, "agentsight");

        assert!(
            entry.parse_status.is_ok(),
            "same-name H2 under different H1 parents must parse Ok, got {:?}",
            entry.parse_status
        );
        assert!(entry.parameters.is_empty());
    }

    // -----------------------------------------------------------------------
    // Name Validation Tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_name_validation_kebab() {
        let content = r#"---
name: web-search
description: Test
---

Body.
"#;

        let entry = parse_skill_md(content, "web-search");

        assert_eq!(entry.metadata.name, "web-search");
        assert!(entry.parse_status.is_ok());
    }

    #[test]
    fn test_name_validation_too_long() {
        let long_name = "a".repeat(65);
        let content = format!(
            r#"---
name: {}
description: Test
---

Body.
"#,
            long_name
        );

        let entry = parse_skill_md(&content, "fallback");

        assert!(entry.parse_status.is_degraded());
    }

    #[test]
    fn test_name_validation_non_kebab() {
        let content = r#"---
name: Web_Search
description: Test
---

Body.
"#;

        let entry = parse_skill_md(content, "web-search");

        assert!(entry.parse_status.is_degraded());
    }

    // -----------------------------------------------------------------------
    // Edge Case Tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_frontmatter_extraction_no_trailing_newline() {
        let content = "---\nname: test\ndescription: Test\n---"; // no newline after ---

        let entry = parse_skill_md(content, "test");

        assert_eq!(entry.metadata.name, "test");
    }

    // -----------------------------------------------------------------------
    // Fence Exactness Tests
    // -----------------------------------------------------------------------

    #[test]
    fn test_thematic_break_opener_is_not_frontmatter() {
        // A 4-dash horizontal rule is a valid Markdown construct, not a
        // frontmatter fence (the fence is exactly three dashes on their
        // own line, per CommonMark/Jekyll/Hugo and the sec-core scanner).
        // The old prefix match treated it as an opener and dropped
        // everything up to the next `---`-prefixed line out of the body.
        let content = "----\n# My Skill\n\nIntro paragraph.\n\n---\n\nDetails.\n";

        let entry = parse_skill_md(content, "my-skill");

        assert!(entry.parse_status.is_degraded()); // no usable frontmatter
        assert!(
            entry.body.contains("# My Skill")
                && entry.body.contains("Intro paragraph.")
                && entry.body.contains("Details."),
            "a thematic-break opener must not truncate the body: {:?}",
            entry.body
        );
        // The description fallback is derived from the full body now; the
        // old code computed it from the truncated body, whose first
        // paragraph was "Details." (everything before the `---` line had
        // been dropped).
        assert_ne!(
            entry.metadata.description, "Details.",
            "the description fallback must not come from a truncated body"
        );
    }

    #[test]
    fn test_longer_dash_opener_is_not_frontmatter() {
        let content = "-----\nA\n---\nB\n";

        let entry = parse_skill_md(content, "demo");

        assert!(entry.parse_status.is_degraded());
        assert!(
            entry.body.contains('A') && entry.body.contains('B'),
            "body must keep content on both sides of the `---` line: {:?}",
            entry.body
        );
    }

    #[test]
    fn test_closer_accepts_dash_run_after_exact_opener() {
        // A longer all-dash closer (`----`, `-----`) is a Markdown
        // thematic break legacy authors used to close frontmatter; the
        // exact-line rule silently degraded those files into the body
        // (the yaml block then smeared into the description fallback),
        // so the closer accepts any all-dash run. The mid-line leak the
        // old prefix match allowed stays fixed: a `---text` line never
        // closes (pinned in test_parse_thematic_break_closes_exact_opener).
        let content = "---\nname: demo\ndescription: d\n----\n\n# Body\n";

        let entry = parse_skill_md(content, "demo");

        assert!(
            entry.parse_status.is_ok(),
            "a thematic-break closer after an exact opener closes: {:?}",
            entry.parse_status
        );
        assert_eq!(
            entry.body, "\n# Body\n",
            "the closer line itself must not leak into the body: {:?}",
            entry.body
        );
        assert_eq!(entry.metadata.description, "d");
    }

    #[test]
    fn test_closer_with_trailing_space_still_closes() {
        // Trailing whitespace after a fence is an editor artifact, not
        // content: it must not leak into the body.
        let content = "---\nname: demo\ndescription: d\n--- \n\nbody\n";

        let entry = parse_skill_md(content, "demo");

        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(
            entry.body, "\nbody\n",
            "the trailing space must not leak into the body"
        );
    }

    #[test]
    fn test_opener_with_trailing_space_still_opens() {
        let content = "--- \nname: demo\ndescription: d\n---\n\nbody\n";

        let entry = parse_skill_md(content, "demo");

        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(
            entry.body, "\nbody\n",
            "the opener's trailing space must not push the file into the no-frontmatter path"
        );
    }

    #[test]
    fn bare_opener_without_closer_preserves_the_whole_content() {
        // Review regression: a fence-shaped opener with NO closing fence
        // keeps the entire content as the body — including the opener
        // line itself — exactly like the pre-rewrite code (its
        // `after_open.ends_with("---")` arm never matched an empty
        // remainder, so these shapes always fell through to
        // whole-content). Trailing whitespace on the opener and either
        // line ending are covered.
        for content in ["---", "--- \n", "---\r\n"] {
            let entry = parse_skill_md(content, "demo");
            assert!(
                entry.parse_status.is_degraded(),
                "{content:?}: no usable frontmatter"
            );
            assert_eq!(
                entry.body, content,
                "{content:?}: the whole input must stay in the body"
            );
        }
    }

    #[test]
    fn test_body_thematic_break_after_frontmatter_is_preserved() {
        // The closer search stops at the FIRST exact fence line; thematic
        // breaks later in the body are body content and must survive.
        let content = "---\nname: demo\ndescription: d\n---\n\nA\n\n----\n\nB\n";

        let entry = parse_skill_md(content, "demo");

        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert!(
            entry.body.contains("----"),
            "a body thematic break must be preserved: {:?}",
            entry.body
        );
    }

    #[test]
    fn test_sections_close_at_following_h1_or_bare_h2_headings() {
        let content = concat!(
            "---\n",
            "name: multi-h1\n",
            "description: Skill with follow-up H1 sections\n",
            "---\n",
            "\n",
            "# Command\n",
            "\n",
            "## Parameters\n",
            "\n",
            "- `target` (string, required): Target host\n",
            "\n",
            "### Optional\n",
            "\n",
            "- `dry-run` (boolean, optional): Dry run flag\n",
            "\n",
            "# Troubleshooting\n",
            "\n",
            "- Verify SSH connectivity before running\n",
            "- Check `journalctl` output\n",
            "\n",
            "## Returns\n",
            "\n",
            "- `exit-code` (integer, required): Command exit status\n",
            "\n",
            " #\tAdditional Notes\n",
            "\n",
            "- Not a return field\n",
        );
        let entry = parse_skill_md(content, "multi-h1");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(entry.parameters.len(), 2);
        assert_eq!(entry.parameters[0].name, "target");
        assert_eq!(entry.parameters[1].name, "dry-run");
        assert_eq!(entry.returns.len(), 1);
        assert_eq!(entry.returns[0].name, "exit-code");

        let bare_h2 = concat!(
            "---\n",
            "name: bare-h2\n",
            "description: Skill with bare H2\n",
            "---\n",
            "\n",
            "## Parameters\n",
            "- `path` (string, required): File path\n",
            "##\n",
            "- Plain bullet after empty H2\n",
        );
        let entry = parse_skill_md(bare_h2, "bare-h2");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(entry.parameters.len(), 1);
        assert_eq!(entry.parameters[0].name, "path");

        let indented_hash = concat!(
            "---\n",
            "name: indented-hash\n",
            "description: Four-space indented hash stays inside section\n",
            "---\n",
            "\n",
            "## Parameters\n",
            "    # Not a CommonMark ATX heading\n",
            "- `limit` (integer, optional): Max items\n",
        );
        let entry = parse_skill_md(indented_hash, "indented-hash");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(entry.parameters.len(), 1);
        assert_eq!(entry.parameters[0].name, "limit");

        let list_item_heading = concat!(
            "---\n",
            "name: demo\n",
            "description: Parameter section with item details\n",
            "---\n",
            "\n",
            "## Parameters\n",
            "\n",
            "- `source` (string, required): Input source\n",
            "\n",
            "  # Source details\n",
            "\n",
            "  Additional information about the source.\n",
            "\n",
            "- `target` (string, required): Output target\n",
        );
        let entry = parse_skill_md(list_item_heading, "demo");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(entry.parameters.len(), 2);
        assert_eq!(entry.parameters[0].name, "source");
        assert_eq!(entry.parameters[1].name, "target");

        let ordered_item_and_top_h1 = concat!(
            "---\n",
            "name: ordered-item\n",
            "description: Three-space heading inside numbered item then top-level H1\n",
            "---\n",
            "\n",
            "## Parameters\n",
            "\n",
            "- `source` (string, required): Input source\n",
            "\n",
            "  ## Source details\n",
            "\n",
            "    ### Deep details\n",
            "\n",
            "- `target` (string, required): Output target\n",
            "\n",
            "# Outside Section\n",
            "\n",
            "- Ordinary prose bullet\n",
        );
        let entry = parse_skill_md(ordered_item_and_top_h1, "ordered-item");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(entry.parameters.len(), 2);
        assert_eq!(entry.parameters[0].name, "source");
        assert_eq!(entry.parameters[1].name, "target");

        let tab_h1_alone = concat!(
            "---\n",
            "name: tab-h1\n",
            "description: Indented tab H1 outside list closes section\n",
            "---\n",
            "\n",
            "## Parameters\n",
            "- `target` (string, required): Output target\n",
            "\n",
            "   #\tTop H1 after paragraph\n",
            "\n",
            "- Trailing bullet\n",
        );
        // Directly after a `- ` item (without unindenting first), indent 3 belongs
        // to that item per CommonMark, so `#\tTop H1` does not close Parameters.
        let nested_h1_entry = parse_skill_md(tab_h1_alone, "tab-h1");
        assert!(
            matches!(
                &nested_h1_entry.parse_status,
                ParseStatus::Degraded(msg) if msg.contains("malformed parameter line: - Trailing bullet")
            ),
            "expected trailing bullet to stay inside Parameters, got {:?}",
            nested_h1_entry.parse_status
        );

        // After a non-list line pops the list stack, 3-space indented H1 is top-level.
        let tab_h1_after_para = tab_h1_alone.replace(
            "- `target` (string, required): Output target\n",
            "- `target` (string, required): Output target\n\nSummary paragraph.\n",
        );
        let entry = parse_skill_md(&tab_h1_after_para, "tab-h1");
        assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
        assert_eq!(entry.parameters.len(), 1);
        assert_eq!(entry.parameters[0].name, "target");
    }

    #[test]
    fn test_split_leading_indent_and_list_marker_rules() {
        // Tab stops expand to multiples of 4 columns.
        assert_eq!(split_leading_indent("\tx"), (4, "x"));
        assert_eq!(split_leading_indent(" \tx"), (4, "x"));
        assert_eq!(split_leading_indent("   \tx"), (4, "x"));
        assert_eq!(split_leading_indent("    \tx"), (8, "x"));
        assert_eq!(split_leading_indent("  x"), (2, "x"));

        // Ordered marker digit limit (1-9 allowed, 10 rejected) and `.` vs `)`.
        let nine = b"123456789) item";
        let ten = b"1234567890. item";
        assert!(parse_list_marker(nine, 0, 0, false).is_some());
        assert!(parse_list_marker(ten, 0, 0, false).is_none());

        // Thematic breaks (`---`, `* * *`) are never list markers.
        assert!(parse_list_marker(b"---", 0, 0, false).is_none());
        assert!(parse_list_marker(b"* * *", 0, 0, false).is_none());
        assert!(parse_list_marker(b"- * *", 0, 0, false).is_some());

        // 5+ spaces after marker falls back to `after_col + 1` content column.
        let (_, _, content_col, has_content) =
            parse_list_marker(b"-     indented-five", 0, 0, false).unwrap();
        assert!(has_content);
        assert_eq!(content_col, 2);

        // Paragraph interruption: empty markers & start != 1 cannot interrupt.
        assert!(parse_list_marker(b"-", 0, 0, true).is_none());
        assert!(parse_list_marker(b"1.", 0, 0, true).is_none());
        assert!(parse_list_marker(b"2. next", 0, 0, true).is_none());
        assert!(parse_list_marker(b"02) next", 0, 0, true).is_none());
        assert!(parse_list_marker(b"1. start", 0, 0, true).is_some());
        assert!(parse_list_marker(b"01) start", 0, 0, true).is_some());
        assert!(parse_list_marker(b"- item", 0, 0, true).is_some());
    }

    #[test]
    fn test_split_sections_list_containers_and_fences() {
        // 5+ spaces after marker (`content_col = 2`), loose blank lines,
        // non-contract H2 inside list item, list-relative fence, and CRLF.
        let rich = concat!(
            "---\n",
            "name: rich-list\n",
            "description: Covers loose lists, 5-space marker fallback, inner H2, and list fences\n",
            "---\n",
            "\n",
            "## Parameters\n",
            "\n",
            "-     `first` (string, required): Wide marker spacing\n",
            "\n",
            "\n",
            "  ## Item Details\n",
            "\n",
            "     ```markdown\n",
            "     ## Parameters\n",
            "     - fake\n",
            "        ```\n",
            "     ```\n",
            "\n",
            "- `second` (integer, optional): Second param\n",
            "\n",
            " # Outer H1 Unindented\n",
            "\n",
            "- Trailing prose bullet\n",
        );
        for doc in [rich.to_owned(), rich.replace('\n', "\r\n")] {
            let entry = parse_skill_md(&doc, "rich-list");
            assert!(entry.parse_status.is_ok(), "{:?}", entry.parse_status);
            assert_eq!(entry.parameters.len(), 2);
            assert_eq!(entry.parameters[0].name, "first");
            assert_eq!(entry.parameters[1].name, "second");
        }

        // Single-line nested markers (`- - x` pushes inner content_col = 4),
        // verified directly through `split_sections` (before param bullet lint).
        let nested_body = concat!(
            "## Parameters\n",
            "- - nested item\n",
            "    # Heading at inner col 4\n",
            "- `kept` (string, required): Kept\n",
        );
        let mut issues = Vec::new();
        let sections = split_sections(nested_body, &mut issues);
        assert!(issues.is_empty(), "{issues:?}");
        assert!(
            sections["Parameters"].contains("- `kept` (string, required): Kept"),
            "nested markers must keep following items in Parameters: {:?}",
            sections.get("Parameters")
        );

        // Non-interrupting lines (`2.`, empty `1.`, 10-digit `1234567890.`,
        // and thematic break `* * *`) after a paragraph must NOT push a list container,
        // so a following top-level `# Outside` still closes Parameters.
        for non_list in ["2. still paragraph", "1.", "1234567890. too long", "* * *"] {
            let md = format!(
                "---\nname: para\ndescription: d\n---\n\n\
                 ## Parameters\n\
                 - `only` (string, required): Only param\n\n\
                 Paragraph text.\n\
                 {non_list}\n\
                  # Outside Heading\n\n\
                 - Trailing prose bullet\n"
            );
            let entry = parse_skill_md(&md, "para");
            assert!(
                entry.parse_status.is_ok(),
                "{non_list}: {:?}",
                entry.parse_status
            );
            assert_eq!(entry.parameters.len(), 1);
            assert_eq!(entry.parameters[0].name, "only");
        }
    }
}
