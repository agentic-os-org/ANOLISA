use ratatui::{
    style::{Color, Modifier, Style},
    text::{Line, Span},
};

#[path = "markdown/blocks.rs"]
mod blocks;
#[path = "markdown/code.rs"]
mod code;
#[path = "markdown/highlight.rs"]
mod highlight;
#[path = "markdown/inline.rs"]
mod inline;
#[path = "markdown/list.rs"]
mod list;
#[path = "markdown/table.rs"]
mod table;

use super::wrap::{compact_rendered_lines, line_is_empty, ordered_list_item, wrap_plain_line};
use blocks::{
    render_plain_heading, render_plain_quote, render_ratatui_heading, render_ratatui_quote,
};
use code::{render_plain_code_block, render_ratatui_code_block, styled_code_block_lines};
use inline::{clean_inline_markdown, inline_text, styled_inline_spans, InlineText};
use list::{render_plain_list_item, render_ratatui_list_item};
use table::{render_plain_markdown_table, render_ratatui_markdown_table};

#[derive(Debug, Clone)]
pub(crate) struct MarkdownRenderModel {
    lines: Vec<MarkdownLine>,
    width: usize,
    language: crate::Language,
}

impl MarkdownRenderModel {
    #[cfg(test)]
    pub(super) fn parse(text: &str, width: usize) -> Self {
        Self::parse_with_language(text, width, crate::Language::EnUs)
    }

    pub(crate) fn parse_with_language(text: &str, width: usize, language: crate::Language) -> Self {
        Self {
            lines: lines_from_markdown(text),
            width,
            language,
        }
    }

    pub(super) fn rich_text_lines(&self) -> Vec<String> {
        render_markdown_lines(
            self.lines.clone(),
            self.width,
            self.language,
            MarkdownRenderMode::Rich,
        )
    }

    pub(super) fn plain_text_lines(&self) -> Vec<String> {
        render_markdown_lines(
            self.lines.clone(),
            self.width,
            self.language,
            MarkdownRenderMode::Plain,
        )
    }

    pub(crate) fn styled_lines(&self) -> Vec<Line<'static>> {
        let i18n = crate::I18n::new(self.language);
        let mut rendered = self
            .lines
            .clone()
            .into_iter()
            .flat_map(|line| styled_lines_from_markdown_line(&i18n, line, self.width))
            .collect::<Vec<_>>();
        rendered = compact_styled_lines(rendered);
        while rendered.last().is_some_and(line_is_empty) {
            rendered.pop();
        }
        rendered
    }

    /// Guide pages keep one blank row between blocks; chat replies stay compact.
    pub(crate) fn spaced_styled_lines(&self) -> Vec<Line<'static>> {
        let i18n = crate::I18n::new(self.language);
        let mut rendered: Vec<Line<'static>> = Vec::new();
        let mut after_heading = false;
        for line in self.lines.clone() {
            let heading = matches!(line, MarkdownLine::Heading { .. });
            let block = styled_lines_from_markdown_line(&i18n, line, self.width);
            if block.iter().all(line_is_empty) {
                continue;
            }
            if !rendered.is_empty() && !after_heading {
                rendered.push(Line::raw(""));
            }
            rendered.extend(block);
            after_heading = heading;
        }
        rendered
    }
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum MarkdownRenderMode {
    Rich,
    Plain,
}

fn render_markdown_lines(
    lines: Vec<MarkdownLine>,
    width: usize,
    language: crate::Language,
    mode: MarkdownRenderMode,
) -> Vec<String> {
    let i18n = crate::I18n::new(language);
    let mut rendered = lines
        .into_iter()
        .flat_map(|line| match line {
            MarkdownLine::Heading { level, text } => match mode {
                MarkdownRenderMode::Rich => render_ratatui_heading(level, &text, width),
                MarkdownRenderMode::Plain => render_plain_heading(level, &text, width),
            },
            MarkdownLine::Text(text) => wrap_plain_line(&text.plain, width),
            MarkdownLine::Quote(text) => match mode {
                MarkdownRenderMode::Rich => render_ratatui_quote(&text.plain, width),
                MarkdownRenderMode::Plain => render_plain_quote(&text.plain, width),
            },
            MarkdownLine::ListItem {
                indent,
                marker,
                text,
            } => match mode {
                MarkdownRenderMode::Rich => {
                    render_ratatui_list_item(&indent, &marker, &text.plain, width)
                }
                MarkdownRenderMode::Plain => {
                    render_plain_list_item(&indent, &marker, &text.plain, width)
                }
            },
            MarkdownLine::Code { language, lines } => match mode {
                MarkdownRenderMode::Rich => {
                    render_ratatui_code_block(&i18n, &language, &lines, width)
                }
                MarkdownRenderMode::Plain => {
                    render_plain_code_block(&i18n, &language, &lines, width)
                }
            },
            MarkdownLine::Table(rows) => match mode {
                MarkdownRenderMode::Rich => render_ratatui_markdown_table(&i18n, &rows, width),
                MarkdownRenderMode::Plain => render_plain_markdown_table(&rows, width),
            },
        })
        .collect::<Vec<_>>();
    rendered = compact_rendered_lines(rendered);
    while rendered.last().is_some_and(|line| line.trim().is_empty()) {
        rendered.pop();
    }
    rendered
}

#[derive(Debug, Clone)]
enum MarkdownLine {
    Heading {
        level: usize,
        text: String,
    },
    Text(InlineText),
    Quote(InlineText),
    ListItem {
        indent: String,
        marker: String,
        text: InlineText,
    },
    Code {
        language: String,
        lines: Vec<String>,
    },
    Table(Vec<Vec<String>>),
}

fn lines_from_markdown(text: &str) -> Vec<MarkdownLine> {
    let mut lines = Vec::new();
    let raw_lines = trim_outer_blank(text).lines().collect::<Vec<_>>();
    let mut idx = 0;

    while idx < raw_lines.len() {
        let raw = raw_lines[idx];
        let line = raw.trim_end();
        if let Some((opening, language)) = code_fence_opening(line) {
            if !lines.last().is_none_or(markdown_line_is_empty) {
                lines.push(MarkdownLine::Text(inline_text("")));
            }
            let mut code_lines = Vec::new();
            idx += 1;
            while idx < raw_lines.len() && !is_closing_code_fence(raw_lines[idx], opening) {
                code_lines.push(raw_lines[idx].trim_end().to_string());
                idx += 1;
            }
            if idx < raw_lines.len() {
                idx += 1;
            }
            lines.push(MarkdownLine::Code {
                language,
                lines: code_lines,
            });
            continue;
        }

        if line.trim().is_empty() {
            lines.push(MarkdownLine::Text(inline_text("")));
            idx += 1;
            continue;
        }

        // Blank lines may separate a nested item from its parent. A stream
        // flushes list items one by one, so the parent can also be in an
        // earlier fragment.
        let nested_item = list_item(line).is_some()
            && lines
                .iter()
                .rfind(|line| !markdown_line_is_empty(line))
                .is_none_or(|last| matches!(last, MarkdownLine::ListItem { .. }));
        if is_indented_code_line(line) && !nested_item {
            if !lines.last().is_none_or(markdown_line_is_empty) {
                lines.push(MarkdownLine::Text(inline_text("")));
            }
            let mut code_lines = Vec::new();
            while idx < raw_lines.len() {
                let code_line = raw_lines[idx].trim_end();
                if code_line.trim().is_empty() {
                    if raw_lines
                        .get(idx + 1)
                        .is_some_and(|next| is_indented_code_line(next))
                    {
                        code_lines.push(String::new());
                        idx += 1;
                        continue;
                    }
                    break;
                }
                if !is_indented_code_line(code_line) {
                    break;
                }
                code_lines.push(strip_indented_code_prefix(code_line).to_string());
                idx += 1;
            }
            lines.push(MarkdownLine::Code {
                language: String::new(),
                lines: code_lines,
            });
            continue;
        }

        if let Some((rows, next_idx)) = markdown_table_at(&raw_lines, idx) {
            lines.push(MarkdownLine::Table(rows));
            idx = next_idx;
            continue;
        }

        if is_table_row(line) && line.trim_start().starts_with('|') {
            // Pipe output without a separator row stays as standalone
            // lines; prose that merely contains a pipe falls through to
            // the paragraph joining below.
            while idx < raw_lines.len()
                && raw_lines[idx].trim_start().starts_with('|')
                && is_table_row(raw_lines[idx])
            {
                lines.push(MarkdownLine::Text(inline_text(raw_lines[idx].trim_end())));
                idx += 1;
            }
            continue;
        } else if let Some(item) = block_quote_item(line) {
            lines.push(MarkdownLine::Quote(inline_text(&item)));
        } else if let Some((indent, marker, item)) = list_item(line) {
            lines.push(MarkdownLine::ListItem {
                indent: indent.to_string(),
                marker: marker.to_string(),
                text: inline_text(item),
            });
        } else if let Some((level, heading)) = heading(line) {
            lines.push(MarkdownLine::Heading {
                level,
                text: clean_inline_markdown(heading),
            });
        } else {
            let mut paragraph = Vec::new();
            while idx < raw_lines.len() {
                let paragraph_line = raw_lines[idx].trim_end();
                if paragraph_line.trim().is_empty()
                    || starts_markdown_block(paragraph_line)
                    || markdown_table_at(&raw_lines, idx).is_some()
                {
                    break;
                }
                paragraph.push(paragraph_line.trim_start().to_string());
                idx += 1;
            }
            lines.push(MarkdownLine::Text(inline_text(&paragraph.join(" "))));
            continue;
        }
        idx += 1;
    }

    while lines.first().is_some_and(markdown_line_is_empty) {
        lines.remove(0);
    }
    while lines.last().is_some_and(markdown_line_is_empty) {
        lines.pop();
    }

    if lines.is_empty() {
        vec![MarkdownLine::Text(inline_text(""))]
    } else {
        lines
    }
}

/// Trims like `str::trim` but keeps the indentation of a leading code fence
/// or list item, which a stream can flush as a fragment of its own. The
/// closing fence is measured against it, and it is the item's nesting level.
fn trim_outer_blank(text: &str) -> &str {
    let text = text.trim_end();
    let body = text.trim_start();
    let line_start = text[..text.len() - body.len()]
        .rfind('\n')
        .map_or(0, |newline| newline + 1);
    let first_line = text[line_start..].lines().next().unwrap_or_default();
    if code_fence_opening(first_line).is_some() || list_item(first_line).is_some() {
        &text[line_start..]
    } else {
        body
    }
}

pub(super) fn is_table_row(line: &str) -> bool {
    if !has_cell_pipe(line) {
        return false;
    }
    // A list item, heading or quote that merely contains a pipe is that
    // block, not a table row. A separator row written without outer pipes
    // ("- | -") starts like a list item, so it is exempt.
    if list_item(line).is_some() || heading(line).is_some() || block_quote_item(line).is_some() {
        return split_table_cells(table_row_body(line))
            .iter()
            .all(|cell| is_table_separator_cell(cell.trim()));
    }
    true
}

/// Whether the line has a pipe that separates table cells. GFM tables may
/// omit the outer pipes ("Name | Value" over "--- | ---"), so any
/// unescaped pipe counts; `\|` is a literal pipe inside a cell.
fn has_cell_pipe(line: &str) -> bool {
    let mut chars = line.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\\' {
            chars.next_if_eq(&'|');
        } else if ch == '|' {
            return true;
        }
    }
    false
}

pub(super) fn is_table_separator_row(line: &str) -> bool {
    if !is_table_row(line) {
        return false;
    }

    split_table_cells(table_row_body(line))
        .into_iter()
        .all(|cell| is_table_separator_cell(cell.trim()))
}

fn markdown_table_at(raw_lines: &[&str], start: usize) -> Option<(Vec<Vec<String>>, usize)> {
    if !is_table_row(raw_lines.get(start)?) || !is_table_separator_row(raw_lines.get(start + 1)?) {
        return None;
    }
    // GFM requires the header and delimiter rows to have the same number
    // of cells; a mismatched pair is plain text, not a table.
    if table_cells(raw_lines[start]).len() != table_cells(raw_lines[start + 1]).len() {
        return None;
    }

    let mut idx = start;
    let mut rows = Vec::new();
    while idx < raw_lines.len() && is_table_row(raw_lines[idx]) {
        rows.push(table_cells(raw_lines[idx]));
        idx += 1;
    }
    Some((rows, idx))
}

fn is_table_separator_cell(cell: &str) -> bool {
    let cell = cell.trim();
    let cell = cell.strip_prefix(':').unwrap_or(cell);
    let cell = cell.strip_suffix(':').unwrap_or(cell);
    !cell.is_empty() && cell.chars().all(|ch| ch == '-')
}

/// The row without its outer pipes. Only one pipe comes off each end, so an
/// empty first or last cell written without spaces (||beta|, |alpha||)
/// survives as a cell instead of shifting the row's columns.
fn table_row_body(line: &str) -> &str {
    let line = line.trim();
    let line = line.strip_prefix('|').unwrap_or(line);
    line.strip_suffix('|').unwrap_or(line)
}

fn table_cells(line: &str) -> Vec<String> {
    split_table_cells(table_row_body(line))
        .into_iter()
        .map(|cell| clean_inline_markdown(&unescape_punctuation(cell.trim())))
        .collect()
}

/// Splits a row at its pipes. `\|` is a literal pipe, also inside a code span;
/// every other backslash stays in the cell.
fn split_table_cells(line: &str) -> Vec<String> {
    let mut cells = Vec::new();
    let mut current = String::new();
    let mut chars = line.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\\' && chars.next_if_eq(&'|').is_some() {
            current.push('|');
        } else if ch == '|' {
            cells.push(std::mem::take(&mut current));
        } else {
            current.push(ch);
        }
    }
    cells.push(current);
    cells
}

/// Drops a backslash that escapes punctuation. Inside a code span and before
/// any other character, as in `C:\Users`, a backslash is literal.
fn unescape_punctuation(cell: &str) -> String {
    let mut text = String::with_capacity(cell.len());
    let mut in_code = false;
    let mut chars = cell.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\\' && !in_code {
            text.push(chars.next_if(char::is_ascii_punctuation).unwrap_or(ch));
            continue;
        }
        if ch == '`' {
            in_code = !in_code;
        }
        text.push(ch);
    }
    text
}

fn markdown_line_is_empty(line: &MarkdownLine) -> bool {
    match line {
        MarkdownLine::Heading { text, .. } => text.trim().is_empty(),
        MarkdownLine::Text(text) => text.plain.trim().is_empty(),
        MarkdownLine::Quote(text) => text.plain.trim().is_empty(),
        MarkdownLine::ListItem { text, .. } => text.plain.trim().is_empty(),
        MarkdownLine::Code { lines, .. } => lines.is_empty(),
        MarkdownLine::Table(rows) => rows.is_empty(),
    }
}

fn styled_lines_from_markdown_line(
    i18n: &crate::I18n,
    line: MarkdownLine,
    width: usize,
) -> Vec<Line<'static>> {
    match line {
        MarkdownLine::Heading { level, text } => render_ratatui_heading(level, &text, width)
            .into_iter()
            .map(Line::from)
            .collect(),
        MarkdownLine::Text(text) => vec![Line::from(styled_inline_spans(&text))],
        MarkdownLine::Quote(text) => render_ratatui_quote(&text.plain, width)
            .into_iter()
            .map(Line::from)
            .collect(),
        MarkdownLine::ListItem {
            indent,
            marker,
            text,
        } => vec![styled_list_line(&indent, &marker, &text)],
        MarkdownLine::Code { language, lines } => {
            styled_code_block_lines(i18n, &language, &lines, width)
        }
        MarkdownLine::Table(rows) => render_ratatui_markdown_table(i18n, &rows, width)
            .into_iter()
            .map(Line::from)
            .collect(),
    }
}

fn styled_list_line(indent: &str, marker: &str, text: &InlineText) -> Line<'static> {
    let rich_marker = if marker.ends_with(". ") {
        marker.to_string()
    } else if indent.is_empty() {
        "• ".to_string()
    } else {
        "◦ ".to_string()
    };
    let mut spans = vec![Span::styled(
        format!("{indent}{rich_marker}"),
        Style::default()
            .fg(Color::Cyan)
            .add_modifier(Modifier::BOLD),
    )];
    spans.extend(styled_inline_spans(text));
    Line::from(spans)
}

fn compact_styled_lines(lines: Vec<Line<'static>>) -> Vec<Line<'static>> {
    lines
        .into_iter()
        .filter(|line| !line_is_empty(line))
        .collect()
}

fn list_item(line: &str) -> Option<(&str, &str, &str)> {
    let indent_len = line
        .char_indices()
        .take_while(|(_, ch)| *ch == ' ')
        .map(|(idx, ch)| idx + ch.len_utf8())
        .last()
        .unwrap_or(0);
    let indent = &line[..indent_len];
    let rest = &line[indent_len..];
    if let Some(item) = rest.strip_prefix("- ").or_else(|| rest.strip_prefix("* ")) {
        return Some((indent, "- ", item));
    }
    let (marker, item) = ordered_list_item(rest)?;
    Some((indent, marker, item))
}

fn block_quote_item(line: &str) -> Option<String> {
    let trimmed = line.trim_start();
    trimmed
        .strip_prefix('>')
        .map(|rest| rest.trim_start().to_string())
}

fn starts_markdown_block(line: &str) -> bool {
    code_fence_opening(line).is_some()
        || is_indented_code_line(line)
        || (line.trim_start().starts_with('|') && is_table_row(line))
        || block_quote_item(line).is_some()
        || list_item(line).is_some()
        || heading(line).is_some()
}

fn is_indented_code_line(line: &str) -> bool {
    line.starts_with("    ") || line.starts_with('\t')
}

fn strip_indented_code_prefix(line: &str) -> &str {
    if let Some(rest) = line.strip_prefix('\t') {
        return rest;
    }

    line.strip_prefix("    ").unwrap_or(line)
}

fn heading(line: &str) -> Option<(usize, &str)> {
    let trimmed = line.trim_start();
    let level = trimmed.chars().take_while(|ch| *ch == '#').count();
    if level == 0 || level > 6 {
        return None;
    }
    let heading = trimmed[level..].trim_start();
    if heading.is_empty() {
        None
    } else {
        Some((level, heading))
    }
}

/// Opening code fence: its backtick count and the columns it is indented by.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(super) struct CodeFence {
    backticks: usize,
    indent: usize,
}

pub(super) fn code_fence_opening(line: &str) -> Option<(CodeFence, String)> {
    let trimmed = line.trim_start();
    let backticks = trimmed.bytes().take_while(|byte| *byte == b'`').count();
    if backticks < 3 {
        return None;
    }
    let rest = &trimmed[backticks..];
    if rest.contains('`') {
        return None;
    }
    let fence = CodeFence {
        backticks,
        indent: indent_columns(line),
    };
    Some((fence, rest.trim().to_string()))
}

pub(super) fn is_closing_code_fence(line: &str, opening: CodeFence) -> bool {
    // A fence inside a list item is indented with it, so the limit of three
    // extra columns counts from the opening fence.
    if indent_columns(line) > opening.indent + 3 {
        return false;
    }
    let trimmed = line.trim_start_matches([' ', '\t']);
    let backticks = trimmed.bytes().take_while(|byte| *byte == b'`').count();
    backticks >= opening.backticks && trimmed[backticks..].trim().is_empty()
}

/// Width of the leading whitespace, with tab stops every four columns.
fn indent_columns(line: &str) -> usize {
    let mut columns = 0;
    for byte in line.bytes() {
        match byte {
            b' ' => columns += 1,
            b'\t' => columns += 4 - columns % 4,
            _ => break,
        }
    }
    columns
}

pub(super) fn markdown_fence_state(text: &str) -> (bool, Option<usize>) {
    let mut open_fence: Option<CodeFence> = None;
    let mut offset = 0usize;
    let mut prev_ended_with_newline = false;
    let mut last_blank_split = None;

    for chunk in text.split_inclusive('\n') {
        let line = chunk.strip_suffix('\n').unwrap_or(chunk);
        let line = line.strip_suffix('\r').unwrap_or(line);
        let next_offset = offset + chunk.len();

        match open_fence {
            None => {
                if let Some((fence, _)) = code_fence_opening(line) {
                    open_fence = Some(fence);
                } else if prev_ended_with_newline && line.is_empty() && chunk.ends_with('\n') {
                    last_blank_split = Some(next_offset);
                }
            }
            Some(fence) => {
                if is_closing_code_fence(line, fence) {
                    open_fence = None;
                }
            }
        }

        prev_ended_with_newline = chunk.ends_with('\n');
        offset = next_offset;
    }

    (open_fence.is_some(), last_blank_split)
}
