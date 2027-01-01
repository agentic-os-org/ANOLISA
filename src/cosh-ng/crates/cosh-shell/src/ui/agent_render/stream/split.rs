use super::super::markdown::{
    code_fence_opening, is_closing_code_fence, is_table_row, is_table_separator_row, CodeFence,
};

// Decides where a streaming Markdown buffer can be cut so the flushed prefix
// renders as a complete fragment and never ends inside a fenced code block.

pub(super) fn stable_markdown_split(text: &str) -> Option<usize> {
    if text.trim().is_empty() {
        return None;
    }

    let scan = StableSplitScan::new(text);

    if let Some(split_at) = scan.blank_line {
        return Some(split_at);
    }

    if table_block_is_open(text) {
        return None;
    }

    if let Some(split_at) = scan.before_fence.or(scan.complete_line) {
        return Some(split_at);
    }

    scan.sentence_boundary
}

// Newest split candidate of each kind whose prefix is outside every fence.
// The scan tracks fence parity once while walking the lines so no prefix is
// rescanned: a fence holding N blank lines would otherwise cost a quadratic
// number of line checks before the earlier safe split is found.
#[derive(Default)]
struct StableSplitScan {
    // End of the newest blank line outside every fence.
    blank_line: Option<usize>,
    // Start of the newest fence-opening line preceded only by text outside every fence.
    before_fence: Option<usize>,
    // End of the newest complete heading, quote, list or indented line outside every fence.
    complete_line: Option<usize>,
    // Newest CJK sentence boundary outside every fence, kept when it sits near the end.
    sentence_boundary: Option<usize>,
}

impl StableSplitScan {
    fn new(text: &str) -> Self {
        let mut scan = Self::default();
        let mut open_fence: Option<CodeFence> = None;
        let mut line_start = 0;
        let mut sentence = None;

        for line in text.split_inclusive('\n') {
            let line_end = line_start + line.len();
            let complete = line.ends_with('\n');
            let body = line.strip_suffix('\n').unwrap_or(line);
            let body = body.strip_suffix('\r').unwrap_or(body);
            // Same fence rule as `markdown_fence_state`: a shorter closer or
            // one indented too far, or an info string with backticks, does not
            // close or open.
            let fence_marker = match open_fence {
                Some(opening) => is_closing_code_fence(body, opening),
                None => code_fence_opening(body).is_some(),
            };

            if open_fence.is_none() {
                let follows_line_break = line_start > 0 && text.as_bytes()[line_start - 1] == b'\n';
                if body.is_empty() && complete && follows_line_break {
                    scan.blank_line = Some(line_end);
                }
                if fence_marker {
                    // The info string belongs to the fence, so the line only
                    // offers the split before it.
                    if follows_line_break && !text[..line_start].trim().is_empty() {
                        scan.before_fence = Some(line_start);
                    }
                } else {
                    if complete && complete_markdown_line_can_flush(body.trim_end()) {
                        scan.complete_line = Some(line_end);
                    }
                    for (offset, ch) in body.char_indices() {
                        if matches!(ch, '。' | '！' | '？') {
                            sentence = Some(line_start + offset + ch.len_utf8());
                        }
                    }
                }
            }

            if fence_marker {
                open_fence = match open_fence {
                    Some(_) => None,
                    None => code_fence_opening(body).map(|(fence, _)| fence),
                };
            }
            line_start = line_end;
        }

        if let Some(boundary) = sentence {
            if boundary >= 24 && text[boundary..].chars().count() <= 16 {
                scan.sentence_boundary = Some(boundary);
            }
        }
        scan
    }
}

fn complete_markdown_line_can_flush(line: &str) -> bool {
    // A separator row written without outer pipes ("- | -") starts like a
    // list item, but flushing at the delimiter would cut the table off
    // before its body. A standard "--- | ---" delimiter is never a flush
    // candidate; keep the single-hyphen form buffered the same way.
    if is_table_separator_row(line) {
        return false;
    }
    let trimmed = line.trim_start();
    heading_line(trimmed)
        || block_quote_line(trimmed)
        || list_item_line(trimmed)
        || indented_code_line(line)
}

fn table_block_is_open(text: &str) -> bool {
    let tail = text
        .rsplit_once("\n\n")
        .map(|(_, tail)| tail)
        .unwrap_or(text);
    let rows = tail
        .lines()
        .filter(|line| !line.trim().is_empty())
        .collect::<Vec<_>>();
    if rows.is_empty() {
        return false;
    }

    for line in &rows {
        if !is_table_row(line) {
            return false;
        }
    }

    match rows.len() {
        1 => true,
        _ => is_table_separator_row(rows[1]),
    }
}

fn heading_line(line: &str) -> bool {
    let level = line.chars().take_while(|ch| *ch == '#').count();
    level > 0 && level <= 6 && line[level..].starts_with(' ')
}

fn block_quote_line(line: &str) -> bool {
    line.starts_with('>')
}

fn list_item_line(line: &str) -> bool {
    line.strip_prefix("- ")
        .or_else(|| line.strip_prefix("* "))
        .is_some()
        || ordered_list_item_line(line)
}

fn ordered_list_item_line(line: &str) -> bool {
    let Some((digits, rest)) = line.split_once('.') else {
        return false;
    };
    !digits.is_empty() && digits.chars().all(|ch| ch.is_ascii_digit()) && rest.starts_with(' ')
}

fn indented_code_line(line: &str) -> bool {
    line.starts_with("    ") || line.starts_with('\t')
}
