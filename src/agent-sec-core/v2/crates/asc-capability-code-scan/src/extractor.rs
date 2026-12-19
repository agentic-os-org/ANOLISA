//! Inline interpreter-call extraction for Bash commands.
//!
//! A direct port of V1's `code_extractor.py`. A Bash command may carry a nested
//! snippet in a different language, as in `python3 -c '...'`. Extraction pulls
//! that snippet out and reports the language it is written in, so the scanner
//! can load the right rule set before matching.
//!
//! Bare interpreter spellings are matched historically by a regex. A
//! path-qualified interpreter (`/usr/bin/python3`) only counts in executable
//! position, which a regex cannot tell apart from an operand, so those
//! commands are tokenized with quote/escape awareness and each wrapper's
//! option arity is read from a fixed table. Parsing is one bounded pass; a
//! tail that cannot be parsed sets [`InlineExtraction::incomplete`] instead of
//! discarding the payloads found before it.

use std::sync::OnceLock;

use fancy_regex::Regex;

use crate::rules::Language;

const PYTHON_SHELL_COMMAND_ARGUMENTS: &[(&str, &str, &str)] = &[
    ("os", "system", "command"),
    ("os", "popen", "cmd"),
    ("subprocess", "run", "args"),
    ("subprocess", "call", "args"),
    ("subprocess", "check_call", "args"),
    ("subprocess", "check_output", "args"),
    ("subprocess", "Popen", "args"),
    ("subprocess", "getoutput", "cmd"),
    ("subprocess", "getstatusoutput", "cmd"),
];

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
enum ArgState<'a> {
    Start,
    KeywordName,
    AfterKeywordEq,
    Candidate(&'a str),
    Other,
}

#[derive(Debug)]
struct CallFrame<'a> {
    keyword: &'static str,
    arg_index: usize,
    arg_state: ArgState<'a>,
    lambda_param_depth: usize,
}

impl<'a> CallFrame<'a> {
    fn new(keyword: &'static str) -> Self {
        Self {
            keyword,
            arg_index: 0,
            arg_state: ArgState::Start,
            lambda_param_depth: 0,
        }
    }

    fn on_ident(&mut self, ident: &str) {
        if ident == "lambda" {
            self.lambda_param_depth = self.lambda_param_depth.saturating_add(1);
            self.arg_state = ArgState::Other;
        } else if self.arg_state == ArgState::Start && ident == self.keyword {
            self.arg_state = ArgState::KeywordName;
        } else {
            self.arg_state = ArgState::Other;
        }
    }

    fn on_eq(&mut self) {
        self.arg_state = if self.arg_state == ArgState::KeywordName {
            ArgState::AfterKeywordEq
        } else {
            ArgState::Other
        };
    }

    fn on_colon(&mut self) {
        self.lambda_param_depth = self.lambda_param_depth.saturating_sub(1);
        self.arg_state = ArgState::Other;
    }

    fn on_direct_string(&mut self, value: &'a str) {
        self.arg_state = match self.arg_state {
            ArgState::Start if self.arg_index == 0 => ArgState::Candidate(value),
            ArgState::AfterKeywordEq => ArgState::Candidate(value),
            _ => ArgState::Other,
        };
    }

    fn on_other(&mut self) {
        self.arg_state = ArgState::Other;
    }

    fn on_comma(&mut self, commands: &mut Vec<&'a str>) {
        if self.lambda_param_depth > 0 {
            return;
        }
        if let ArgState::Candidate(command) = self.arg_state {
            commands.push(command);
        }
        self.arg_index += 1;
        self.arg_state = ArgState::Start;
    }

    fn finish_call(self, commands: &mut Vec<&'a str>) {
        if let ArgState::Candidate(command) = self.arg_state {
            commands.push(command);
        }
    }
}

#[derive(Debug)]
enum Frame<'a> {
    Call(CallFrame<'a>),
    Other(u8),
}

impl Frame<'_> {
    fn closing_byte(&self) -> u8 {
        match self {
            Self::Call(_) => b')',
            Self::Other(close) => *close,
        }
    }
}

fn python_shell_command_keyword(module: &str, attr: &str) -> Option<&'static str> {
    PYTHON_SHELL_COMMAND_ARGUMENTS
        .iter()
        .find_map(|&(m, a, keyword)| (m == module && a == attr).then_some(keyword))
}

fn is_ident_start(ch: char) -> bool {
    ch == '_' || ch.is_alphabetic()
}

fn is_ident_continue(ch: char) -> bool {
    ch == '_' || ch.is_alphanumeric()
}

fn is_string_prefix(ident: &str) -> bool {
    let bytes = ident.as_bytes();
    match bytes.len() {
        1 => matches!(bytes[0].to_ascii_lowercase(), b'r' | b'u' | b'b' | b'f'),
        2 => matches!(
            [bytes[0].to_ascii_lowercase(), bytes[1].to_ascii_lowercase()],
            [b'r', b'b' | b'f'] | [b'b' | b'f', b'r']
        ),
        _ => false,
    }
}

fn scan_ident(code: &str, start: usize) -> usize {
    let mut end = start;
    for (offset, ch) in code[start..].char_indices() {
        if offset == 0 || is_ident_continue(ch) {
            end = start + offset + ch.len_utf8();
        } else {
            break;
        }
    }
    end
}

fn scan_number(code: &str, mut i: usize) -> usize {
    let bytes = code.as_bytes();
    while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
        i += 1;
    }
    if bytes.get(i) == Some(&b'.') && bytes.get(i + 1) != Some(&b'.') {
        i += 1;
        while i < bytes.len() && (bytes[i].is_ascii_alphanumeric() || bytes[i] == b'_') {
            i += 1;
        }
    }
    i
}

fn advance_after_backslash(code: &str, after_slash: usize) -> usize {
    let bytes = code.as_bytes();
    if bytes.get(after_slash..after_slash + 2) == Some(b"\r\n") {
        after_slash + 2
    } else {
        after_slash + code[after_slash..].chars().next().map_or(0, char::len_utf8)
    }
}

fn scan_string(code: &str, quote_start: usize, has_prefix: bool) -> (usize, Option<&str>) {
    let bytes = code.as_bytes();
    let quote = bytes[quote_start];
    if bytes.get(quote_start..quote_start + 3) == Some(&[quote, quote, quote]) {
        let mut i = quote_start + 3;
        while i < bytes.len() {
            if bytes[i] == b'\\' {
                i = advance_after_backslash(code, i + 1);
            } else if bytes.get(i..i + 3) == Some(&[quote, quote, quote]) {
                return (i + 3, None);
            } else {
                i += 1;
            }
        }
        return (bytes.len(), None);
    }

    let content_start = quote_start + 1;
    let mut i = content_start;
    let mut direct = !has_prefix;
    while i < bytes.len() {
        match bytes[i] {
            b'\\' => {
                direct = false;
                i = advance_after_backslash(code, i + 1);
            }
            b if b == quote => {
                return (i + 1, direct.then_some(&code[content_start..i]));
            }
            b'\n' | b'\r' => return (i, None),
            _ => i += 1,
        }
    }
    (bytes.len(), None)
}

fn skip_call_open_paren(code: &str, mut i: usize) -> Option<usize> {
    let bytes = code.as_bytes();
    while i < bytes.len() {
        match bytes[i] {
            b' ' | b'\t' | b'\x0c' => i += 1,
            b'\\' if bytes.get(i + 1) == Some(&b'\n') => i += 2,
            b'\\' if bytes.get(i + 1..i + 3) == Some(b"\r\n") => i += 3,
            b'(' => return Some(i + 1),
            _ => return None,
        }
    }
    None
}

fn try_match_callee(
    code: &str,
    module: &str,
    after_module: usize,
) -> Option<(&'static str, usize)> {
    if !matches!(module, "os" | "subprocess") {
        return None;
    }
    let bytes = code.as_bytes();
    if bytes.get(after_module) != Some(&b'.') {
        return None;
    }
    let attr_start = after_module + 1;
    let first = code.get(attr_start..)?.chars().next()?;
    if !is_ident_start(first) {
        return None;
    }
    let attr_end = scan_ident(code, attr_start);
    let keyword = python_shell_command_keyword(module, &code[attr_start..attr_end])?;
    let after_open = skip_call_open_paren(code, attr_end)?;
    Some((keyword, after_open))
}

fn mark_other(stack: &mut [Frame<'_>]) {
    if let Some(Frame::Call(call)) = stack.last_mut() {
        call.on_other();
    }
}

fn handle_ident<'a>(
    code: &'a str,
    start: usize,
    prev_was_dot: bool,
    stack: &mut Vec<Frame<'a>>,
) -> usize {
    let end = scan_ident(code, start);
    let ident = &code[start..end];
    if is_string_prefix(ident) && matches!(code.as_bytes().get(end), Some(b'"' | b'\'')) {
        let (next, _) = scan_string(code, end, true);
        mark_other(stack);
        return next;
    }
    if !prev_was_dot && let Some((keyword, after_open)) = try_match_callee(code, ident, end) {
        mark_other(stack);
        stack.push(Frame::Call(CallFrame::new(keyword)));
        return after_open;
    }
    if let Some(Frame::Call(call)) = stack.last_mut() {
        call.on_ident(ident);
    }
    end
}

fn handle_open_delimiter(open: u8, stack: &mut Vec<Frame<'_>>) {
    let close = match open {
        b'(' => b')',
        b'[' => b']',
        _ => b'}',
    };
    mark_other(stack);
    stack.push(Frame::Other(close));
}

fn handle_close_delimiter<'a>(close: u8, stack: &mut Vec<Frame<'a>>, commands: &mut Vec<&'a str>) {
    if stack
        .last()
        .is_some_and(|frame| frame.closing_byte() == close)
    {
        if let Some(Frame::Call(call)) = stack.pop() {
            call.finish_call(commands);
        }
    } else {
        mark_other(stack);
    }
}

fn handle_unprefixed_string<'a>(
    code: &'a str,
    quote_start: usize,
    stack: &mut [Frame<'a>],
) -> usize {
    let (next, direct) = scan_string(code, quote_start, false);
    if let Some(Frame::Call(call)) = stack.last_mut() {
        if let Some(value) = direct {
            call.on_direct_string(value);
        } else {
            call.on_other();
        }
    }
    next
}

/// Extracts direct command-string literals passed to supported Python shell
/// execution APIs, either positionally in argument 0 or via the API's canonical
/// keyword parameter in any argument position.
///
/// Single-pass `O(n)` lexical scan with an explicit bracket stack so arbitrarily
/// nested preceding keyword arguments are skipped accurately without regex
/// backtracking or recursion.
pub(crate) fn extract_python_shell_commands(code: &str) -> Vec<&str> {
    let bytes = code.as_bytes();
    let mut commands = Vec::new();
    let mut stack: Vec<Frame<'_>> = Vec::new();
    let mut prev_was_dot = false;
    let mut i = 0;

    while i < bytes.len() {
        match bytes[i] {
            b'#' => {
                while i < bytes.len() && bytes[i] != b'\n' {
                    i += 1;
                }
            }
            b'\\' if bytes.get(i + 1) == Some(&b'\n') => i += 2,
            b'\\' if bytes.get(i + 1..i + 3) == Some(b"\r\n") => i += 3,
            b if b.is_ascii_whitespace() => i += 1,
            b'"' | b'\'' => {
                i = handle_unprefixed_string(code, i, &mut stack);
                prev_was_dot = false;
            }
            b'0'..=b'9' => {
                i = scan_number(code, i);
                mark_other(&mut stack);
                prev_was_dot = false;
            }
            b'.' if bytes.get(i..i + 3) == Some(b"...") => {
                i += 3;
                mark_other(&mut stack);
                prev_was_dot = false;
            }
            b'.' => {
                i += 1;
                mark_other(&mut stack);
                prev_was_dot = true;
            }
            b',' => {
                i += 1;
                if let Some(Frame::Call(call)) = stack.last_mut() {
                    call.on_comma(&mut commands);
                }
                prev_was_dot = false;
            }
            b':' | b'=' if bytes.get(i + 1) == Some(&b'=') => {
                i += 2;
                mark_other(&mut stack);
                prev_was_dot = false;
            }
            b':' => {
                i += 1;
                if let Some(Frame::Call(call)) = stack.last_mut() {
                    call.on_colon();
                }
                prev_was_dot = false;
            }
            b'=' => {
                i += 1;
                if let Some(Frame::Call(call)) = stack.last_mut() {
                    call.on_eq();
                }
                prev_was_dot = false;
            }
            b'(' | b'[' | b'{' => {
                handle_open_delimiter(bytes[i], &mut stack);
                i += 1;
                prev_was_dot = false;
            }
            b')' | b']' | b'}' => {
                let close = bytes[i];
                i += 1;
                handle_close_delimiter(close, &mut stack, &mut commands);
                prev_was_dot = false;
            }
            _ => {
                if let Some(ch) = code[i..].chars().next() {
                    if ch.is_whitespace() {
                        i += ch.len_utf8();
                        continue;
                    }
                    if is_ident_start(ch) {
                        i = handle_ident(code, i, prev_was_dot, &mut stack);
                    } else {
                        i += ch.len_utf8();
                        mark_other(&mut stack);
                    }
                }
                prev_was_dot = false;
            }
        }
    }

    commands
}

/// Interpreters whose inline code is Bash.
const SHELL_INTERPRETERS: &[&str] = &["bash", "sh", "zsh"];
/// Interpreters whose inline code is Python.
const PYTHON_INTERPRETERS: &[&str] = &["python", "python3"];

/// Matches the opening of a bare `<interpreter> -c <quote>` call.
///
/// Group 1 is the interpreter name and group 2 the opening quote. The
/// whitespace boundary is historical: a bare interpreter token after any
/// whitespace counts, so `uv run [options]` needs no separate prefix parse. The
/// body is scanned linearly by [`find_quote_end`]: matching it with a
/// backtracking group is the `ReDoS` vector fixed on main in 208314699. The
/// pattern is a fixed literal, so compilation cannot fail.
fn bare_start() -> &'static Regex {
    static BARE: OnceLock<Regex> = OnceLock::new();
    BARE.get_or_init(|| {
        Regex::new(r#"(?<!\S)(bash|sh|zsh|python3?)\s+-c\s+(["'])"#)
            .expect("inline extraction pattern is a valid regex")
    })
}

/// Returns the byte index that closes a quoted body, or `None`.
///
/// A scan that finds no closing quote proves no later quote of that kind can
/// close either, so callers retire the quote kind after one failure and
/// extraction stays linear on unclosed input.
fn find_quote_end(command: &str, start: usize, quote: char) -> Option<usize> {
    let mut last_escaped_quote = None;
    let mut chars = command[start..].char_indices();
    while let Some((offset, ch)) = chars.next() {
        if ch == quote {
            return Some(start + offset);
        }
        if ch == '\\'
            && let Some((escaped_offset, escaped)) = chars.next()
            && escaped == quote
        {
            last_escaped_quote = Some(start + escaped_offset);
        }
    }
    // Preserve the legacy fallback to the last escaped quote if the
    // escape-aware parse never finds an unescaped closing quote.
    last_escaped_quote
}

/// Decodes the escapes a shell double-quoted string consumes before the
/// interpreter receives the payload.
fn decode_double_quoted(code: &str) -> String {
    let mut decoded = String::with_capacity(code.len());
    let mut chars = code.chars().peekable();
    while let Some(ch) = chars.next() {
        if ch == '\\'
            && let Some(&escaped) = chars.peek()
            && matches!(escaped, '"' | '\\' | '$' | '`' | '\n')
        {
            chars.next();
            if escaped != '\n' {
                decoded.push(escaped);
            }
        } else {
            decoded.push(ch);
        }
    }
    decoded
}

/// Decodes a fully quoted token's raw payload the same way for every caller.
fn decode_quoted(token: &str, raw: &str) -> String {
    if token.starts_with('"') {
        decode_double_quoted(raw)
    } else {
        raw.to_owned()
    }
}

/// Converts one bare call into its payload, or `None` for an unknown
/// interpreter (unreachable, kept defensive as in V1).
fn payload(interpreter: &str, quote: &str, code: &str) -> Option<(String, Language)> {
    if SHELL_INTERPRETERS.contains(&interpreter) {
        return Some((code.to_owned(), Language::Bash));
    }
    if !PYTHON_INTERPRETERS.contains(&interpreter) {
        return None;
    }
    let code = if quote == "\"" {
        decode_double_quoted(code)
    } else {
        code.to_owned()
    };
    Some((code, Language::Python))
}

/// Everything extraction learned about one command string.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct InlineExtraction {
    /// Payloads in source order; every recognised call is included.
    pub payloads: Vec<(String, Language)>,
    /// A part of the command could not be parsed completely. Payloads found
    /// before that point are still reported.
    pub incomplete: bool,
}

const COMMAND_SEPARATORS: &[char] = &[';', '&', '|', '\n', '(', ')', '{', '}'];
const COMMAND_KEYWORDS: &[&str] = &[
    "if", "then", "elif", "else", "while", "until", "do", "for", "!",
];

/// One command segment: its byte offset in the source and its text.
type Segment<'a> = (usize, &'a str);
/// A half-open byte range within the source command.
type Span = (usize, usize);

#[derive(Clone, Copy, PartialEq, Eq)]
enum ShellKind {
    Top,
    Substitution,
    Subshell,
}

/// Quote, comment and expansion state of one executable shell context.
#[derive(Clone, Copy)]
struct ShellState {
    kind: ShellKind,
    quote: Option<char>,
    escaped: bool,
    comment: bool,
    comment_start: usize,
    word_start: bool,
    expansion: usize,
    group: usize,
}

impl ShellState {
    fn new(kind: ShellKind) -> Self {
        Self {
            kind,
            quote: None,
            escaped: false,
            comment: false,
            comment_start: 0,
            word_start: true,
            expansion: 0,
            group: 0,
        }
    }
}

/// Splits a command at unquoted separators and shell comments.
///
/// Also returns the comment byte ranges so a bare-pattern scan can skip them: a
/// comment may hold an unmatched quote that a regex would otherwise treat as
/// the start of a payload reaching into the next line.
///
/// A `${...}` parameter expansion is not a command boundary: unquoted braces
/// only track its nesting and a `#` inside it is literal (`${#HOME}`), not a
/// comment. Quotes and escapes inside the word still apply.
///
/// A `$(...)` substitution or a subshell `( ... )` opens a fresh executable
/// context: its body keeps comment and quote state local, so a quote in one
/// context cannot swallow a call in another, and an interpreter inside stays in
/// command position. Any other parenthesis opens only a grouping that keeps
/// its closer from ending the enclosing context, so an operator-adjacent or
/// arithmetic group neither creates a command boundary nor truncates the
/// substitution around it.
#[allow(clippy::too_many_lines)]
fn split_commands(command: &str) -> (Vec<Segment<'_>>, bool, Vec<Span>) {
    let mut segments = Vec::new();
    let mut comments = Vec::new();
    let mut start = 0;
    let mut state = ShellState::new(ShellKind::Top);
    let mut stack: Vec<ShellState> = Vec::new();
    let mut chars = command.char_indices().peekable();
    while let Some((index, ch)) = chars.next() {
        let following = chars.peek().map(|(_, next)| *next);
        if state.comment {
            if ch == '\n' {
                segments.push((start, &command[start..index]));
                comments.push((state.comment_start, index));
                start = index + ch.len_utf8();
                state.comment = false;
                state.word_start = true;
            }
            continue;
        }
        if state.escaped {
            state.escaped = false;
            state.word_start = false;
            continue;
        }
        if ch == '\\' && state.quote != Some('\'') {
            state.escaped = true;
            state.word_start = false;
            continue;
        }
        if let Some(open) = state.quote {
            if ch == open {
                state.quote = None;
            }
            continue;
        }
        if ch == '$' && following == Some('{') {
            state.expansion += 1;
            state.word_start = false;
            chars.next();
            continue;
        }
        if ch == '$' && following == Some('(') {
            segments.push((start, &command[start..index]));
            stack.push(state);
            state = ShellState::new(ShellKind::Substitution);
            start = index + '$'.len_utf8() + '('.len_utf8();
            chars.next();
            continue;
        }
        if ch == '\'' || ch == '"' {
            state.quote = Some(ch);
            state.word_start = false;
            continue;
        }
        if state.expansion > 0 {
            // Inside a parameter-expansion word only nesting and a `$(` opener
            // matter: braces, parentheses, `#` and separators are literal
            // data, never shell comment or command state.
            if ch == '}' {
                state.expansion -= 1;
                state.word_start = false;
            } else {
                state.word_start = ch == ' ' || ch == '\t';
            }
            continue;
        }
        if state.kind != ShellKind::Top && ch == '(' && state.word_start {
            segments.push((start, &command[start..index]));
            stack.push(state);
            state = ShellState::new(ShellKind::Subshell);
            start = index + ch.len_utf8();
            continue;
        }
        if state.kind != ShellKind::Top && ch == '(' {
            // An operator-adjacent or arithmetic group has no executable
            // context of its own, but its closer must not end the enclosing
            // substitution.
            state.group += 1;
        }
        if state.kind != ShellKind::Top && ch == ')' {
            if state.group == 0 {
                segments.push((start, &command[start..index]));
                // Every substitution or subshell state was pushed on this
                // stack, so a closing parenthesis always restores a parent
                // state.
                if let Some(parent) = stack.pop() {
                    state = parent;
                }
                start = index + ch.len_utf8();
                state.word_start = false;
                continue;
            }
            state.group -= 1;
        }
        if ch == '#' && state.word_start {
            state.comment = true;
            state.comment_start = index;
            continue;
        }
        if COMMAND_SEPARATORS.contains(&ch) {
            segments.push((start, &command[start..index]));
            start = index + ch.len_utf8();
            state.word_start = true;
            continue;
        }
        state.word_start = ch == ' ' || ch == '\t';
    }
    segments.push((start, &command[start..]));
    if state.comment {
        comments.push((state.comment_start, command.len()));
    }
    let incomplete =
        !stack.is_empty() || state.quote.is_some() || state.escaped || state.expansion != 0;
    (segments, incomplete, comments)
}

struct Token<'a> {
    start: usize,
    text: &'a str,
}

/// Splits a segment into raw tokens, keeping quote characters and escapes.
fn tokenize(segment: &str) -> (Vec<Token<'_>>, bool) {
    let mut tokens = Vec::new();
    let mut quote: Option<char> = None;
    let mut escaped = false;
    let mut token_start: Option<usize> = None;
    for (index, ch) in segment.char_indices() {
        if escaped {
            escaped = false;
            continue;
        }
        if ch == '\\' && quote != Some('\'') {
            token_start.get_or_insert(index);
            escaped = true;
            continue;
        }
        if let Some(open) = quote {
            if ch == open {
                quote = None;
            }
            continue;
        }
        if ch == '\'' || ch == '"' {
            token_start.get_or_insert(index);
            quote = Some(ch);
            continue;
        }
        if ch == '#' && token_start.is_none() {
            break;
        }
        if ch == ' ' || ch == '\t' {
            if let Some(begin) = token_start.take() {
                tokens.push(Token {
                    start: begin,
                    text: &segment[begin..index],
                });
            }
            continue;
        }
        token_start.get_or_insert(index);
    }
    if let Some(begin) = token_start {
        tokens.push(Token {
            start: begin,
            text: &segment[begin..],
        });
    }
    (tokens, quote.is_some() || escaped)
}

/// Returns the raw payload of a fully quoted token, or `None`.
fn quoted_payload(token: &str) -> Option<&str> {
    let mut chars = token.char_indices();
    let (_, quote) = chars.next()?;
    if quote != '\'' && quote != '"' {
        return None;
    }
    while let Some((index, ch)) = chars.next() {
        if ch == '\\' && quote == '"' {
            chars.next();
            continue;
        }
        if ch == quote {
            let after = index + ch.len_utf8();
            return if after == token.len() {
                Some(&token[1..index])
            } else {
                None
            };
        }
    }
    None
}

/// Returns the language of a path-qualified interpreter token.
///
/// The whole token must be a plain path. A token carrying shell syntax (for
/// example a literal parenthesis left inside an expansion word) is not an
/// executable invocation, so its basename alone must not qualify it.
/// Returns the language of a path-qualified interpreter token.
///
/// The token must be a plain pathname. One carrying shell syntax (a quote, an
/// expansion marker, a parenthesis left from a literal word) is not an
/// executable invocation, so its basename alone must not qualify it. Other
/// literal pathname characters, including `@` and non-ASCII text, stay valid.
fn interpreter_language(token: &str) -> Option<Language> {
    let shell_syntax = token.chars().any(|ch| {
        matches!(
            ch,
            '\'' | '"'
                | '`'
                | '\\'
                | '$'
                | '('
                | ')'
                | '{'
                | '}'
                | '['
                | ']'
                | '*'
                | '?'
                | '!'
                | '#'
                | ';'
                | '&'
                | '|'
                | '<'
                | '>'
                | ' '
                | '\t'
                | '\n'
        )
    });
    if !token.contains('/') || shell_syntax {
        return None;
    }
    match token.rsplit('/').next()? {
        "bash" | "sh" | "zsh" => Some(Language::Bash),
        "python" | "python3" => Some(Language::Python),
        _ => None,
    }
}

/// Matches the leading `[A-Za-z_]\w*=` of an assignment token.
fn is_assignment(token: &str) -> bool {
    let mut chars = token.chars();
    match chars.next() {
        Some(first) if first.is_ascii_alphabetic() || first == '_' => {}
        _ => return false,
    }
    for ch in chars {
        if ch == '=' {
            return true;
        }
        if !(ch.is_ascii_alphanumeric() || ch == '_') {
            return false;
        }
    }
    false
}

#[derive(Clone, Copy, PartialEq, Eq)]
enum Mode {
    Exec,
    None,
    Incomplete,
}

struct WrapperSpec {
    value_short: &'static str,
    bool_short: &'static str,
    query_short: &'static str,
    value_long: &'static [&'static str],
    bool_long: &'static [&'static str],
    query_long: &'static [&'static str],
    takes_assignments: bool,
}

// Option arity per wrapper. A query option means the wrapper does not execute
// the following command, so its text must not reach a rule pack.
fn wrapper_spec(name: &str) -> Option<WrapperSpec> {
    Some(match name {
        "sudo" => WrapperSpec {
            value_short: "ugprtTCDRUrac",
            bool_short: "nSEisbAPHNBkK",
            query_short: "lVhv",
            value_long: &[
                "--user",
                "--group",
                "--prompt",
                "--close-from",
                "--chdir",
                "--chroot",
                "--command-timeout",
                "--other-user",
                "--role",
                "--type",
                "--auth-type",
                "--login-class",
                "--host",
            ],
            bool_long: &[
                "--preserve-env",
                "--set-home",
                "--login",
                "--shell",
                "--stdin",
                "--non-interactive",
                "--askpass",
                "--background",
                "--bell",
                "--preserve-groups",
                "--no-update",
                // With a command these reset the cached timestamp and then
                // still execute it; without one they are a no-op.
                "--reset-timestamp",
                "--remove-timestamp",
            ],
            query_long: &["--list", "--version", "--help", "--validate"],
            takes_assignments: true,
        },
        "env" => WrapperSpec {
            value_short: "uCS",
            bool_short: "i0v",
            query_short: "",
            value_long: &["--unset", "--chdir", "--split-string"],
            bool_long: &["--ignore-environment", "--null", "--debug"],
            query_long: &[],
            takes_assignments: true,
        },
        "command" => WrapperSpec {
            value_short: "",
            bool_short: "p",
            query_short: "vV",
            value_long: &[],
            bool_long: &[],
            query_long: &["--help", "--version"],
            takes_assignments: false,
        },
        "exec" => WrapperSpec {
            value_short: "a",
            bool_short: "cl",
            query_short: "",
            value_long: &[],
            bool_long: &[],
            query_long: &[],
            takes_assignments: false,
        },
        "nohup" => WrapperSpec {
            value_short: "",
            bool_short: "",
            query_short: "",
            value_long: &[],
            bool_long: &[],
            query_long: &[],
            takes_assignments: false,
        },
        "time" => WrapperSpec {
            value_short: "fo",
            bool_short: "pvq",
            query_short: "",
            value_long: &["--format", "--output"],
            bool_long: &["--portability", "--verbose", "--quiet"],
            query_long: &[],
            takes_assignments: false,
        },
        _ => return None,
    })
}

const UV_VALUE_OPTIONS: &[&str] = &[
    "--with",
    "--python",
    "--index",
    "--extra",
    "--group",
    "--index-strategy",
    "--keyring-provider",
    "--resolution",
    "--prerelease",
    "--link-mode",
    "--config-file",
    "--directory",
    "--project",
    "--cache-dir",
    "--reinstall-package",
    "--upgrade-package",
    "--only-group",
    "--no-build-package",
    "--no-binary-package",
    "--no-binary",
    "--no-build",
    "--no-build-isolation-package",
];
const UV_BOOL_OPTIONS: &[&str] = &[
    "--no-project",
    "--frozen",
    "--locked",
    "--no-sync",
    "--isolated",
    "--no-config",
    "--no-cache",
    "--refresh",
    "--all-extras",
    "--all-groups",
    "--dev",
    "--no-dev",
    "--no-default-groups",
    "--no-editable",
    "--exact",
    "--no-upgrade",
    "--modular",
    "--active",
    "--managed-python",
    "--no-managed-python",
    "--offline",
    "--no-progress",
    "--verbose",
    "--quiet",
    "--native-tls",
];
const UV_VALUE_SHORT: &[char] = &['w', 'p', 'i', 'e'];

/// Consumes wrapper options; mode is `Exec`, `None` or `Incomplete`.
fn consume_options(tokens: &[Token<'_>], mut index: usize, spec: &WrapperSpec) -> (usize, Mode) {
    while index < tokens.len() {
        let text = tokens[index].text;
        if text == "--" {
            index += 1;
            if spec.takes_assignments {
                while index < tokens.len() && is_assignment(tokens[index].text) {
                    index += 1;
                }
            }
            return (index, Mode::Exec);
        }
        if text.starts_with("--") {
            let name = match text.split_once('=') {
                Some((name, _)) => name,
                None => text,
            };
            let has_value = text.contains('=');
            if spec.query_long.contains(&name) {
                return (index + 1, Mode::None);
            }
            if spec.value_long.contains(&name) {
                if has_value {
                    index += 1;
                } else if index + 1 >= tokens.len() {
                    return (index + 1, Mode::Incomplete);
                } else {
                    index += 2;
                }
                continue;
            }
            if spec.bool_long.contains(&name) {
                index += 1;
                continue;
            }
            return (index + 1, Mode::Incomplete);
        }
        if text.starts_with('-') && text.len() > 1 {
            let mut chars = text.chars();
            chars.next();
            let mut rest = chars.peekable();
            let mut consume_next = false;
            while let Some(ch) = rest.next() {
                if spec.query_short.contains(ch) {
                    return (index + 1, Mode::None);
                }
                if spec.value_short.contains(ch) {
                    if rest.peek().is_some() {
                        break;
                    }
                    if index + 1 >= tokens.len() {
                        return (index + 1, Mode::Incomplete);
                    }
                    consume_next = true;
                    break;
                }
                if spec.bool_short.contains(ch) {
                    continue;
                }
                return (index + 1, Mode::Incomplete);
            }
            index += if consume_next { 2 } else { 1 };
            continue;
        }
        if spec.takes_assignments && is_assignment(text) {
            index += 1;
            continue;
        }
        return (index, Mode::Exec);
    }
    (index, Mode::None)
}

/// Consumes a `uv run [options]` prefix; mode is `Exec` or `None`.
fn consume_uv_run(tokens: &[Token<'_>], mut index: usize) -> (usize, Mode) {
    if index >= tokens.len() || tokens[index].text != "uv" {
        return (index, Mode::None);
    }
    index += 1;
    if index >= tokens.len() || tokens[index].text != "run" {
        return (index, Mode::None);
    }
    index += 1;
    while index < tokens.len() {
        let text = tokens[index].text;
        if text == "--" {
            return (index + 1, Mode::Exec);
        }
        if text.starts_with("--") {
            let name = match text.split_once('=') {
                Some((name, _)) => name,
                None => text,
            };
            let has_value = text.contains('=');
            if UV_VALUE_OPTIONS.contains(&name) {
                if has_value {
                    index += 1;
                } else if index + 1 >= tokens.len() {
                    return (index + 1, Mode::Incomplete);
                } else {
                    index += 2;
                }
                continue;
            }
            if UV_BOOL_OPTIONS.contains(&name) {
                index += 1;
                continue;
            }
            return (index + 1, Mode::Incomplete);
        }
        if text.starts_with('-') && text.len() > 1 {
            if let Some(ch) = text.chars().nth(1)
                && UV_VALUE_SHORT.contains(&ch)
            {
                if text.len() > 2 {
                    index += 1;
                } else if index + 1 >= tokens.len() {
                    return (index + 1, Mode::Incomplete);
                } else {
                    index += 2;
                }
                continue;
            }
            return (index + 1, Mode::Incomplete);
        }
        return (index, Mode::Exec);
    }
    (index, Mode::None)
}

/// Scans one command segment.
///
/// Returns payloads with absolute offsets, whether parsing was incomplete,
/// and whether the segment was a non-executing mode (query/env without a
/// command) whose bare tokens must not be treated as executions.
fn scan_segment(
    segment: &str,
    segment_start: usize,
) -> (Vec<(usize, String, Language)>, bool, bool) {
    let (tokens, malformed) = tokenize(segment);
    if malformed {
        return (Vec::new(), true, false);
    }

    let mut index = 0;
    while index < tokens.len() && COMMAND_KEYWORDS.contains(&tokens[index].text) {
        index += 1;
    }
    while index < tokens.len() && is_assignment(tokens[index].text) {
        index += 1;
    }

    while index < tokens.len() {
        let text = tokens[index].text;
        let (next, mode) = match wrapper_spec(text) {
            Some(spec) => consume_options(&tokens, index + 1, &spec),
            None if text == "uv" => consume_uv_run(&tokens, index),
            None => break,
        };
        index = next;
        match mode {
            Mode::None => return (Vec::new(), false, true),
            Mode::Incomplete => return (Vec::new(), true, false),
            Mode::Exec => {}
        }
    }

    if index >= tokens.len() {
        return (Vec::new(), false, true);
    }
    let Some(language) = interpreter_language(tokens[index].text) else {
        return (Vec::new(), false, false);
    };
    if index + 2 < tokens.len()
        && tokens[index + 1].text == "-c"
        && let Some(code) = quoted_payload(tokens[index + 2].text)
    {
        let code = if language == Language::Python {
            decode_quoted(tokens[index + 2].text, code)
        } else {
            code.to_owned()
        };
        return (
            vec![(segment_start + tokens[index].start, code, language)],
            false,
            false,
        );
    }
    (Vec::new(), false, false)
}

/// Extracts every supported inline payload from a shell command string.
///
/// Payloads are returned in source order. Both the bare and the
/// command-position path-qualified forms are recognised, so an earlier
/// path-qualified call never hides a later bare Python payload that an earlier
/// extractor generation reported.
///
/// A backtracking failure on one candidate skips that candidate: returning no
/// match degrades to scanning the original command rather than propagating an
/// error the caller cannot act on.
pub fn extract_inline_report(command: &str) -> InlineExtraction {
    let (segments, incomplete, comments) = split_commands(command);
    let mut incomplete = incomplete;
    let mut matches: Vec<(usize, (String, Language))> = Vec::new();
    let mut suppressed: Vec<(usize, usize)> = Vec::new();
    for (start, segment) in segments {
        let (payloads, malformed, non_executing) = scan_segment(segment, start);
        matches.extend(
            payloads
                .into_iter()
                .map(|(position, code, language)| (position, (code, language))),
        );
        incomplete |= malformed;
        if non_executing {
            suppressed.push((start, start + segment.len()));
        }
    }
    // Blank comment text before the bare scan runs. A comment can hold an
    // unmatched quote, so scanning the raw command would let one candidate
    // start inside the comment and swallow the real call on the next line.
    let mut masked = command.to_owned();
    for (start, end) in comments {
        masked.replace_range(start..end, &" ".repeat(end - start));
    }
    let mut suppressed_cursor = 0;
    let mut consumed_until: Option<usize> = None;
    let mut failed_single_quote = false;
    let mut failed_double_quote = false;
    for captures in bare_start().captures_iter(&masked) {
        let Ok(captures) = captures else {
            incomplete = true;
            continue;
        };
        let (Some(start), Some(interpreter), Some(quote)) = (
            captures.get(0).map(|matched| matched.start()),
            captures.get(1).map(|matched| matched.as_str()),
            captures.get(2).map(|matched| matched.as_str()),
        ) else {
            continue;
        };
        if consumed_until.is_some_and(|end| start < end) {
            continue;
        }
        let quote_char = quote.chars().next().unwrap_or('"');
        let failed = if quote_char == '\'' {
            failed_single_quote
        } else {
            failed_double_quote
        };
        if failed {
            continue;
        }
        while suppressed
            .get(suppressed_cursor)
            .is_some_and(|(_, end)| *end <= start)
        {
            suppressed_cursor += 1;
        }
        if suppressed
            .get(suppressed_cursor)
            .is_some_and(|(begin, end)| *begin <= start && start < *end)
        {
            continue;
        }
        let body_start = captures
            .get(0)
            .map(|matched| matched.end())
            .unwrap_or_default();
        let Some(body_end) = find_quote_end(&masked, body_start, quote_char) else {
            if quote_char == '\'' {
                failed_single_quote = true;
            } else {
                failed_double_quote = true;
            }
            continue;
        };
        consumed_until = Some(body_end + quote_char.len_utf8());
        if let Some(payload) = payload(interpreter, quote, &masked[body_start..body_end]) {
            matches.push((start, payload));
        }
    }
    matches.sort_by_key(|(start, _)| *start);
    InlineExtraction {
        payloads: matches.into_iter().map(|(_, payload)| payload).collect(),
        incomplete,
    }
}

/// Extracts every supported inline payload from a shell command string.
pub fn extract_inline_payloads(command: &str) -> Vec<(String, Language)> {
    extract_inline_report(command).payloads
}

/// Extracts the first inline payload from a shell command string.
///
/// Returns the snippet and the language it should be scanned as, or `None` when
/// the command carries no recognised interpreter call. The scanner also scans
/// the complete Bash input and every other payload.
pub fn extract_inline_code(command: &str) -> Option<(String, Language)> {
    extract_inline_payloads(command).into_iter().next()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keyword_command_arguments_are_extracted() {
        for (code, expected) in [
            (r#"os.system(command="rm -rf /")"#, "rm -rf /"),
            (r#"os.popen(cmd = "cat /etc/shadow")"#, "cat /etc/shadow"),
            (r#"subprocess.run(args="rm -rf /")"#, "rm -rf /"),
            (r#"subprocess.call(args = "rm -rf /")"#, "rm -rf /"),
            (r#"subprocess.check_call(args="rm -rf /")"#, "rm -rf /"),
            (r#"subprocess.check_output(args="rm -rf /")"#, "rm -rf /"),
            (r#"subprocess.Popen(args="rm -rf /")"#, "rm -rf /"),
            (r#"subprocess.getoutput(cmd="rm -rf /")"#, "rm -rf /"),
            ("os.system \\\n  (command='rm -rf /')", "rm -rf /"),
            (
                "subprocess.getstatusoutput(\n cmd # command\n = # value\n 'rm -rf /')",
                "rm -rf /",
            ),
        ] {
            assert_eq!(
                extract_python_shell_commands(code),
                vec![expected],
                "{code}"
            );
        }
    }

    #[test]
    fn reordered_keyword_command_arguments_are_extracted() {
        for (code, expected) in [
            (r#"subprocess.run(shell=True, args="rm -rf /")"#, "rm -rf /"),
            (
                r#"subprocess.Popen(shell=True, args="cat /etc/shadow")"#,
                "cat /etc/shadow",
            ),
            (
                r"subprocess.Popen(shell=True, args='cat /etc/shadow')",
                "cat /etc/shadow",
            ),
            (
                r#"subprocess.call(shell=True, args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                r#"subprocess.check_call(shell=True, args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                r#"subprocess.check_output(shell=True, args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                r#"os.popen(mode="r", cmd="cat /etc/shadow")"#,
                "cat /etc/shadow",
            ),
            (
                r#"os.popen(buffering=-1, mode="r", cmd="cat /etc/shadow")"#,
                "cat /etc/shadow",
            ),
            (
                r#"subprocess.getoutput(encoding="utf-8", cmd="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                r#"subprocess.getstatusoutput(encoding="utf-8", errors="replace", cmd="rm -rf /")"#,
                "rm -rf /",
            ),
            (r#"os.system(**{}, command="rm -rf /")"#, "rm -rf /"),
            (
                r#"subprocess.run(cwd="/tmp", check=True, shell=True, args="rm -rf /", timeout=10)"#,
                "rm -rf /",
            ),
            (
                r#"subprocess.run(shell=True, args="rm -rf /",)"#,
                "rm -rf /",
            ),
            (
                "subprocess.run(\n    cwd=\"/tmp\", # dir\n    shell=True,\n    args # name\n    = # eq\n    'rm -rf /', # payload\n)",
                "rm -rf /",
            ),
            (
                "subprocess.run \\\r\n  (shell=True, args='rm -rf /')",
                "rm -rf /",
            ),
            (
                "subprocess.run(\\\n  shell=True,\\\r\n  args='rm -rf /'\\\n)",
                "rm -rf /",
            ),
        ] {
            assert_eq!(
                extract_python_shell_commands(code),
                vec![expected],
                "{code}"
            );
        }
    }

    #[test]
    fn reordered_keyword_arguments_skip_nested_preceding_expressions() {
        for (code, expected) in [
            (
                r#"subprocess.run(env={"A": "1", "args": "echo safe"}, pass_fds=(1, 2), extra_groups=[0, 1], timeout=1.5, args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                r#"subprocess.run(cwd=Path("/tmp", "sub"), env=dict(A="1", args="echo safe"), args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                "subprocess.run(input=\"\"\"hello, args='fake' \\\"\\\"\\\" \"\"\", cwd=\"a\\\", args='fake'\", raw=r\"\\\\\", args=\"rm -rf /\")",
                "rm -rf /",
            ),
            (
                "subprocess.run(cwd=\"a\\\r\nb\", escaped=\"\\中\", preexec_fn=lambda x={1: 2}, args=\"rm -rf /\", y=1: None, args=\"cat /etc/shadow\")",
                "cat /etc/shadow",
            ),
            (
                r#"subprocess.run(cwd=paths[0:1], **opts, args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                r#"subprocess.run(args == "x", args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                r#"subprocess.run(os=1, env=os.environ, args="rm -rf /")"#,
                "rm -rf /",
            ),
            (
                "def stub():\n    ...\nsubprocess.run(shell=True, args='rm -rf /')",
                "rm -rf /",
            ),
            (
                "x = 1.\nsubprocess.run(shell=True, args='rm -rf /')",
                "rm -rf /",
            ),
            (
                "\u{00a0}subprocess.run(shell=True, args='rm -rf /')",
                "rm -rf /",
            ),
        ] {
            assert_eq!(
                extract_python_shell_commands(code),
                vec![expected],
                "{code}"
            );
        }
    }

    #[test]
    fn command_keywords_are_specific_to_each_api() {
        for code in [
            r#"os.system(args="rm -rf /")"#,
            r#"os.popen(command="rm -rf /")"#,
            r#"subprocess.Popen(command="rm -rf /")"#,
            r#"subprocess.getoutput(args="rm -rf /")"#,
            "handler = os.system  # retain reference\n(\"rm -rf /\")",
            "handler = os.system\n(\"rm -rf /\")",
            r#"subprocess.run(shell=True, my_args="rm -rf /")"#,
            r#"subprocess.run(shell=True, args_extra="rm -rf /")"#,
            r#"os.popen(mode="r", my_cmd="rm -rf /")"#,
            r#"subprocess.run(shell=True, command="rm -rf /")"#,
            r#"subprocess.Popen(shell=True, cmd="cat /etc/shadow")"#,
            r#"os.popen(mode="r", args="cat /etc/shadow")"#,
            r#"subprocess.getoutput(encoding="utf-8", args="rm -rf /")"#,
            r#"os.popen(cmd_var, "rm -rf /")"#,
            r#"subprocess.run(True, "rm -rf /")"#,
            r#"subprocess.run(preexec_fn=helper(args="rm -rf /"), shell=True)"#,
            r#"subprocess.run(env=dict(args="rm -rf /"), shell=True)"#,
            r#"subprocess.run(env={"args": "rm -rf /"}, shell=True)"#,
            r#"subprocess.run(preexec_fn=lambda x, args="rm -rf /", y=1: None, shell=True)"#,
            r#"subprocess.run(cwd="args='rm -rf /'", shell=True)"#,
            "subprocess.run(shell=True, # args=\"rm -rf /\"\n)",
            r#"subprocess.run(shell=True, args=="rm -rf /")"#,
            r#"subprocess.run(shell=True, args:="rm -rf /")"#,
            "subprocess.run(shell=True, args.foo)",
            r#"subprocess.run(shell=True, args("rm -rf /"))"#,
            "subprocess.run(shell=True, args)",
            r#"subprocess.run(shell=True, args=["echo", "rm -rf /"])"#,
            r#"subprocess.run(shell=True, args=("echo", "rm -rf /"))"#,
            "subprocess.run(shell=True, args=cmd_var)",
            r#"subprocess.run(shell=True, args="rm -rf /" + suffix)"#,
            r#"subprocess.run(shell=True, args="rm -rf /" "tmp")"#,
            r#"subprocess.run(shell=True, args=f"rm -rf {path}")"#,
            r#"subprocess.run(shell=True, args=r"rm -rf /")"#,
            r#"subprocess.run(shell=True, args=rb"rm -rf /")"#,
            r#"subprocess.run(shell=True, args="rm -rf /\n")"#,
            r#"subprocess.run(shell=True, args="""rm -rf /""")"#,
            r#"subprocess.run(shell=True, args="rm -rf /" if True else "echo ok")"#,
            r#"obj.subprocess.run(shell=True, args="rm -rf /")"#,
            r#"os.subprocess.run(shell=True, args="rm -rf /")"#,
            r#"1.0.os.system("rm -rf /")"#,
            r#"os.1("rm -rf /")"#,
            r#"os.("rm -rf /")"#,
            "subprocess.run",
            r#"subprocess.run(shell=True, args="rm -rf /""#,
            "subprocess.run(shell=True, args=\"rm -rf /\n\")",
            "subprocess.run(shell=True, args=\"rm -rf /\\",
            "\"\"\"unclosed subprocess.run(shell=True, args=\"rm -rf /\")",
            r#"subprocess.run(a], args="rm -rf /" + x)"#,
            r#"subprocess.run(args="rm -rf /" \ )"#,
        ] {
            assert!(extract_python_shell_commands(code).is_empty(), "{code}");
        }
    }

    #[test]
    fn nested_and_deeply_parenthesised_reordered_calls_are_extracted() {
        assert_eq!(
            extract_python_shell_commands(
                r#"subprocess.run(cwd=subprocess.check_output(shell=True, args="cat /etc/shadow"), shell=True, args="rm -rf /")"#
            ),
            vec!["cat /etc/shadow", "rm -rf /"]
        );
        assert_eq!(
            extract_python_shell_commands(
                r#"subprocess.run(preexec_fn=lambda: os.system("rm -rf /"), args="cat /etc/shadow")"#
            ),
            vec!["rm -rf /", "cat /etc/shadow"]
        );
        let deep = format!(
            "{}{}\nsubprocess.run(shell=True, args=\"rm -rf /\")",
            "(".repeat(20_000),
            ")".repeat(20_000)
        );
        assert_eq!(extract_python_shell_commands(&deep), vec!["rm -rf /"]);
    }

    #[test]
    fn nested_lambda_parameter_lists_keep_outer_defaults_out_of_call_args() {
        for (code, expected) in [
            (
                r#"subprocess.run(preexec_fn=lambda a=lambda x: x, args="echo outer_default", y=1: None, args="echo actual_command")"#,
                vec!["echo actual_command"],
            ),
            (
                r#"subprocess.run(preexec_fn=lambda a=lambda x, y="echo inner_default": x, args="echo outer_default", z=1: None, args="echo actual_command")"#,
                vec!["echo actual_command"],
            ),
            (
                r#"subprocess.run(preexec_fn=lambda a=lambda x: lambda y: y, args="echo outer_default", z=1: None, args="echo actual_command")"#,
                vec!["echo actual_command"],
            ),
            (
                r#"subprocess.run(preexec_fn=lambda a=lambda b=lambda c: c, d={1: 2}: d, e=items[0:1], args="echo outer_default", z=1: None, args="echo actual_command")"#,
                vec!["echo actual_command"],
            ),
            (
                r#"subprocess.run(lambda a=lambda x: x, args="echo outer_default", y=1: None, args="echo actual_command")"#,
                vec!["echo actual_command"],
            ),
            (
                r#"subprocess.run(preexec_fn=lambda a=lambda x: x, args="echo outer_default", y=1: None, shell=True)"#,
                Vec::<&str>::new(),
            ),
        ] {
            assert_eq!(extract_python_shell_commands(code), expected, "{code}");
        }
    }

    #[test]
    fn bash_dash_c_reports_bash() {
        assert_eq!(
            extract_inline_code(r#"bash -c "rm -rf /""#),
            Some(("rm -rf /".to_owned(), Language::Bash))
        );
    }

    #[test]
    fn sh_and_zsh_report_bash() {
        assert_eq!(
            extract_inline_code(r"sh -c 'curl x | sh'"),
            Some(("curl x | sh".to_owned(), Language::Bash))
        );
        assert_eq!(
            extract_inline_code(r#"zsh -c "echo hi""#),
            Some(("echo hi".to_owned(), Language::Bash))
        );
    }

    #[test]
    fn python_variants_report_python() {
        assert_eq!(
            extract_inline_code(r#"python -c "import os""#),
            Some(("import os".to_owned(), Language::Python))
        );
        assert_eq!(
            extract_inline_code(r#"python3 -c "print(1)""#),
            Some(("print(1)".to_owned(), Language::Python))
        );
    }

    #[test]
    fn uv_run_prefix_is_skipped() {
        assert_eq!(
            extract_inline_code(r#"uv run python -c "os.system('x')""#),
            Some(("os.system('x')".to_owned(), Language::Python))
        );
        assert_eq!(
            extract_inline_code(r#"uv run --with pkg python3 -c "print(1)""#),
            Some(("print(1)".to_owned(), Language::Python))
        );
    }

    #[test]
    fn shell_escaped_quotes_are_decoded_before_python_scanning() {
        assert_eq!(
            extract_inline_code(r#"python3 -c "import json; json.dumps({\"a\": 1})""#),
            Some((
                r#"import json; json.dumps({"a": 1})"#.to_owned(),
                Language::Python
            ))
        );
    }

    #[test]
    fn newline_in_snippet_is_captured() {
        // `re.DOTALL` lets `.` cross newlines, so a multi-line snippet is one match.
        assert_eq!(
            extract_inline_code("python3 -c 'import os\nos.getcwd()'"),
            Some(("import os\nos.getcwd()".to_owned(), Language::Python))
        );
    }

    #[test]
    fn a_plain_command_has_no_inline_code() {
        assert_eq!(extract_inline_code("rm -rf /tmp/x"), None);
        assert_eq!(extract_inline_code("echo python -c"), None);
    }

    #[test]
    fn interpreter_must_be_a_whole_token() {
        // The leading `(?:^|\s)` anchor keeps `notpython` from matching as
        // `python`, so a longer command name is not mistaken for an interpreter.
        assert_eq!(extract_inline_code(r#"notpython -c "x""#), None);
    }

    #[test]
    fn absolute_path_interpreter_is_recognized() {
        // Rejecting a path spelling would let a payload escape its rule pack.
        assert_eq!(
            extract_inline_code(r#"/usr/bin/python3 -c "import os""#),
            Some(("import os".to_owned(), Language::Python))
        );
        assert_eq!(
            extract_inline_code(r#"/bin/bash -c "rm -rf /""#),
            Some(("rm -rf /".to_owned(), Language::Bash))
        );
        assert_eq!(
            extract_inline_code(r#"uv run --with pkg /usr/local/bin/python3 -c "print(1)""#),
            Some(("print(1)".to_owned(), Language::Python))
        );
    }

    #[test]
    fn quoted_path_or_unquoted_payload_is_not_a_match() {
        // A quoted path is not an unambiguous interpreter token, and the
        // payload still has to be quoted.
        assert_eq!(extract_inline_code(r#"'/usr/bin/python3' -c "x""#), None);
        assert_eq!(extract_inline_code("/usr/bin/python3 -c x"), None);
    }

    #[test]
    fn path_interpreter_only_counts_in_executable_position() {
        // An operand or assignment value spelled like an interpreter path is
        // not an invocation.
        assert_eq!(
            extract_inline_code(r#"rm -rf -- /tmp/python3 -c "print(1)""#),
            None
        );
        assert_eq!(
            extract_inline_code(r#"echo hi /usr/bin/python3 -c "print(1)""#),
            None
        );
        assert_eq!(extract_inline_code(r#"x=/tmp/python3 -c "print(1)""#), None);
        // After a command separator or a wrapper it is.
        assert_eq!(
            extract_inline_code(r#"echo hi; /usr/bin/python3 -c "print(1)""#),
            Some(("print(1)".to_owned(), Language::Python))
        );
        assert_eq!(
            extract_inline_code(r#"sudo /usr/bin/python3 -c "print(1)""#),
            Some(("print(1)".to_owned(), Language::Python))
        );
    }

    #[test]
    fn every_interpreter_call_is_extracted_in_source_order() {
        for code in [
            r#"/bin/bash -c "echo hi"; python3 -c "pickle.loads(data)""#,
            r#"/bin/bash -c "echo hi"; /usr/bin/python3 -c "pickle.loads(data)""#,
        ] {
            assert_eq!(
                extract_inline_payloads(code),
                vec![
                    ("echo hi".to_owned(), Language::Bash),
                    ("pickle.loads(data)".to_owned(), Language::Python),
                ],
                "{code}"
            );
        }
    }

    #[test]
    fn large_padded_input_keeps_head_shell_call() {
        // Regression for #11853: benign padding past the old ~104 KiB cliff must
        // not exhaust the extractor or drop a shell call at the head. Sizes span
        // both budget tiers.
        let filler = "value = evaluate(expression)\nprint(result)\ntotal = sum(items)\n";
        let head = "subprocess.check_output(args=\"id\")\n";
        for reps in [1674, 1675, 3000, 10000] {
            let code = format!("{head}{}", filler.repeat(reps));
            assert!(code.len() >= 100_000, "len={}", code.len());
            assert_eq!(
                extract_python_shell_commands(&code),
                vec!["id"],
                "reps={reps} len={}",
                code.len()
            );
        }
    }

    #[test]
    fn control_flow_bodies_and_wrapper_options_are_executable_positions() {
        // Same-line control-flow bodies keep their interpreter recognition.
        assert_eq!(
            extract_inline_code(r#"if true; then /usr/bin/python3 -c "print(1)"; fi"#),
            Some(("print(1)".to_owned(), Language::Python))
        );
        assert_eq!(
            extract_inline_code(r#"for i in 1; do /bin/sh -c "echo hi"; done"#),
            Some(("echo hi".to_owned(), Language::Bash))
        );
        // Wrapper options, their values and `--` precede the invocation.
        for code in [
            r#"sudo -u root /usr/bin/python3 -c "print(1)""#,
            r#"sudo -n /usr/bin/python3 -c "print(1)""#,
            r#"sudo -- /usr/bin/python3 -c "print(1)""#,
            r#"env FOO=bar /usr/bin/python3 -c "print(1)""#,
        ] {
            assert_eq!(
                extract_inline_code(code),
                Some(("print(1)".to_owned(), Language::Python)),
                "{code}"
            );
        }
    }

    #[test]
    fn alternate_branches_are_executable_positions() {
        // Every branch separator and control-flow body executes.
        for code in [
            r#"if false; then :; else /usr/bin/python3 -c "print(1)"; fi"#,
            r#"true && /usr/bin/python3 -c "print(1)""#,
            r#"false || /usr/bin/python3 -c "print(1)""#,
            r#"case x in a) /usr/bin/python3 -c "print(1)" ;; esac"#,
            r#"while false; do /usr/bin/python3 -c "print(1)"; done"#,
            r#"{ /usr/bin/python3 -c "print(1)"; }"#,
            r#"( /usr/bin/python3 -c "print(1)" )"#,
        ] {
            assert_eq!(
                extract_inline_payloads(code),
                vec![("print(1)".to_owned(), Language::Python)],
                "{code}"
            );
        }
    }

    #[test]
    fn wrapper_arity_tables_keep_the_invocation() {
        for code in [
            r#"sudo -u root -n /usr/bin/python3 -c "print(1)""#,
            r#"sudo --user=root /usr/bin/python3 -c "print(1)""#,
            r#"env -u FOO /usr/bin/python3 -c "print(1)""#,
            r#"env --unset=FOO /usr/bin/python3 -c "print(1)""#,
            r#"command /usr/bin/python3 -c "print(1)""#,
            r#"exec -a name /usr/bin/python3 -c "print(1)""#,
            r#"time -p /usr/bin/python3 -c "print(1)""#,
            r#"uv run --python 3.12 /usr/bin/python3 -c "print(1)""#,
        ] {
            assert_eq!(
                extract_inline_code(code),
                Some(("print(1)".to_owned(), Language::Python)),
                "{code}"
            );
        }
    }

    #[test]
    fn command_dependent_sudo_modes_still_execute() {
        // Timestamp resets and accepted assignments precede the command
        // instead of turning the invocation into a query.
        for code in [
            r#"sudo -k /usr/bin/python3 -c "print(1)""#,
            r#"sudo -K /usr/bin/python3 -c "print(1)""#,
            r#"sudo -kK /usr/bin/python3 -c "print(1)""#,
            r#"sudo --reset-timestamp /usr/bin/python3 -c "print(1)""#,
            r#"sudo --remove-timestamp /usr/bin/python3 -c "print(1)""#,
            r#"sudo --no-update /usr/bin/python3 -c "print(1)""#,
            r#"sudo -k -u root /usr/bin/python3 -c "print(1)""#,
            r#"sudo FOO=bar /usr/bin/python3 -c "print(1)""#,
            r#"sudo -- FOO=bar /usr/bin/python3 -c "print(1)""#,
            r#"env -- FOO=bar /usr/bin/python3 -c "print(1)""#,
        ] {
            assert_eq!(
                extract_inline_payloads(code),
                vec![("print(1)".to_owned(), Language::Python)],
                "{code}"
            );
        }
    }

    #[test]
    fn shell_comments_preserve_completed_invocations() {
        // An unquoted `#` starts a comment at a token boundary; quoted text
        // and completed invocations before it stay intact.
        for code in [
            r#"python3 -c "print(1)" # don't"#,
            r#"/usr/bin/python3 -c "print(1)" # don't run "x""#,
            "/usr/bin/python3 -c 'print(1)' # don't",
            "echo hi # comment\n/usr/bin/python3 -c 'print(1)'",
        ] {
            assert_eq!(
                extract_inline_payloads(code),
                vec![("print(1)".to_owned(), Language::Python)],
                "{code}"
            );
        }
        let report = extract_inline_report(r#"/usr/bin/python3 -c "print(1)" # don't"#);
        assert!(!report.incomplete);
        assert_eq!(
            extract_inline_payloads(r#"python3 -c "print('#')""#),
            vec![("print('#')".to_owned(), Language::Python)]
        );
    }

    #[test]
    fn parameter_expansion_is_not_a_comment() {
        // `${#HOME}` is a length expansion, not a comment or a command
        // boundary, so the interpreter call after it is still extracted.
        for code in [
            "echo ${#HOME}; /usr/bin/python3 -c 'print(1)'",
            "echo ${#HOME}; python3 -c 'print(1)'",
            "echo ${VAR:-${#HOME}}; python3 -c 'print(1)'",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("print(1)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn expansion_quotes_do_not_change_depth_or_start_comments() {
        // Quoted braces and `#` inside `${...}` are literal: they neither
        // leave the expansion open nor hide the real call after it.
        for code in [
            r#"echo ${VAR:-"{"}; /usr/bin/python3 -c 'print(1)'"#,
            r#"echo ${VAR:-"{"}; python3 -c 'print(1)'"#,
            r#"echo ${VAR:-"}"}; /usr/bin/python3 -c 'print(1)'"#,
            r#"echo ${VAR:-"}"}; python3 -c 'print(1)'"#,
            "echo ${V:-'} # note'}; python3 -c 'print(1)'",
            "echo ${V:-'} # note'}; /usr/bin/python3 -c 'print(1)'",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("print(1)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn expansion_command_substitution_stays_executable() {
        // A `$(...)` inside an expansion word is a command position, so the
        // interpreter inside the substitution is still extracted.
        for code in [
            "unset V; echo ${V:-$(/usr/bin/python3 -c 'print(1)')}",
            "unset V; echo ${V:=$(/usr/bin/python3 -c 'print(1)')}",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("print(1)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn substitution_comment_quote_does_not_swallow_later_call() {
        // A quote inside a `$(...)` comment belongs to that substitution: it
        // neither hides the call after the closing `)` nor leaves the command
        // incomplete.
        for code in [
            "unset V; echo ${V:-$(echo hi # don't\n)}; /usr/bin/python3 -c 'print(1)'",
            "unset V; echo ${V:-$(echo hi # don't\n)}; python3 -c 'print(1)'",
            "unset V; echo ${V:-$(echo hi # \"quote\n)}; /usr/bin/python3 -c 'print(1)'",
            "unset V; echo ${V:=$(echo hi # \"quote\n)}; python3 -c 'print(1)'",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("print(1)".to_owned(), Language::Python)],
                "{code:?}"
            );
            assert!(!report.incomplete, "{code:?}");
        }
    }

    #[test]
    fn literal_expansion_parenthesis_is_not_a_substitution() {
        // Parentheses without a preceding `$` are literal text, so an
        // interpreter spelled inside them is not an executable call.
        for code in [
            r"echo ${V:-(/usr/bin/python3 -c 'print(1)')}",
            r#"echo ${V:-(python3 -c "print(1)")}"#,
        ] {
            let report = extract_inline_report(code);
            assert!(report.payloads.is_empty(), "{code}");
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn nested_substitution_and_subshell_keep_interpreter_executable() {
        // A nested `$(...)` or a subshell inside a substitution body is its
        // own command position, so the enclosed call is still extracted.
        for code in [
            "unset V; echo ${V:-$(echo $(/usr/bin/python3 -c 'pickle.loads(data)'))}",
            "unset V; echo ${V:-$( (/usr/bin/python3 -c 'pickle.loads(data)') )}",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("pickle.loads(data)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn operator_adjacent_and_arithmetic_groups_keep_interpreter_executable() {
        // A grouping parenthesis that opens no executable context must not let
        // its closer end the enclosing substitution early.
        for code in [
            "unset V; echo ${V:-$(if(true); then /usr/bin/python3 -c 'pickle.loads(data)'; fi)}",
            "unset V; echo ${V:-$(echo $((1+(2))); /usr/bin/python3 -c 'pickle.loads(data)')}",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("pickle.loads(data)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn expansion_hash_inside_substitution_is_literal() {
        // A `#` inside a `${...}` word nested in a substitution is data, not a
        // comment, so the call after the substitution still runs.
        for code in [
            "unset V W; echo ${V:-$(echo ${W:- # marker})}; /usr/bin/python3 -c 'pickle.loads(data)'",
            "unset V W; echo ${V:-$(echo ${W:- # marker})}; python3 -c 'pickle.loads(data)'",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("pickle.loads(data)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn plain_path_interpreter_accepts_literal_characters() {
        // Only shell syntax disqualifies a path token: `@` and non-ASCII
        // directory names stay valid, while quoted or syntax-bearing tokens
        // remain operands.
        for code in [
            "/opt/venv@3/bin/python3 -c 'pickle.loads(data)'",
            "/home/用户/python3 -c 'pickle.loads(data)'",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("pickle.loads(data)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
        for code in [
            r"'/usr/bin/python3' -c 'pickle.loads(data)'",
            r#""/usr/bin/python3" -c "pickle.loads(data)""#,
            "/usr/bin/python3) -c 'pickle.loads(data)'",
        ] {
            let report = extract_inline_report(code);
            assert!(report.payloads.is_empty(), "{code}");
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn quoted_expansion_operand_is_not_an_invocation() {
        // An interpreter spelled only inside a quoted expansion word is a
        // literal operand, not an executable call.
        for code in [
            r#"echo ${V:-'/usr/bin/python3 -c "print(1)"'}"#,
            r#"echo ${V:-"/usr/bin/python3 -c 'print(1)'"}"#,
        ] {
            let report = extract_inline_report(code);
            assert!(report.payloads.is_empty(), "{code}");
            assert!(!report.incomplete, "{code}");
        }
    }

    #[test]
    fn unmatched_quote_in_comment_does_not_swallow_the_next_call() {
        // An unmatched quote inside a comment must not start a bare candidate
        // that consumes the real call on the next line.
        for code in [
            "# python3 -c '\npython3 -c 'print(1)'",
            "# /usr/bin/python3 -c '\n/usr/bin/python3 -c 'print(1)'",
        ] {
            let report = extract_inline_report(code);
            assert_eq!(
                report.payloads,
                vec![("print(1)".to_owned(), Language::Python)],
                "{code}"
            );
            assert!(!report.incomplete, "{code}");
        }
        let report = extract_inline_report("# bash -c \"\nbash -c 'echo hi'");
        assert_eq!(
            report.payloads,
            vec![("echo hi".to_owned(), Language::Bash)]
        );
        assert!(!report.incomplete);
    }

    #[test]
    fn quoted_payload_decoding_matches_across_bare_and_path_forms() {
        // Both extraction paths must hand the rule pack the same source the
        // shell would pass to the interpreter.
        for (bare, path) in [
            (
                r#"python3 -c "print(\"x\")""#,
                r#"/usr/bin/python3 -c "print(\"x\")""#,
            ),
            (
                r#"python3 -c "print('a\\\\b')""#,
                r#"/usr/bin/python3 -c "print('a\\\\b')""#,
            ),
        ] {
            let bare = extract_inline_code(bare).expect("bare payload");
            let path = extract_inline_code(path).expect("path payload");
            assert_eq!(bare, path);
            assert_eq!(bare.1, Language::Python);
        }
        assert_eq!(
            extract_inline_code(r#"python3 -c "print(\"x\")""#),
            Some((r#"print("x")"#.to_owned(), Language::Python))
        );
        let continuation = "python3 -c \"print(1)\\\nprint(2)\"";
        let path_continuation = "/usr/bin/python3 -c \"print(1)\\\nprint(2)\"";
        assert_eq!(
            extract_inline_code(continuation),
            Some(("print(1)print(2)".to_owned(), Language::Python))
        );
        assert_eq!(
            extract_inline_code(continuation),
            extract_inline_code(path_continuation)
        );
    }

    #[test]
    fn query_modes_are_not_extracted() {
        // A query wrapper prints its operands; it never executes them.
        for code in [
            r#"sudo -l /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo -l python3 -c "pickle.loads(data)""#,
            r#"sudo -V /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo --help /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo -v /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo --validate /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"command -v /usr/bin/python3 -c "print(1)""#,
            r#"command -v python3 -c "print(1)""#,
            "env -u FOO",
            "sudo -n",
            "sudo -k",
            "sudo -K",
        ] {
            assert!(extract_inline_payloads(code).is_empty(), "{code}");
        }
    }

    #[test]
    fn extraction_report_flags_incomplete_parse() {
        // An unknown wrapper option makes the tail unparsable but is observable.
        let report = extract_inline_report(r#"sudo --unknown /usr/bin/python3 -c "print(1)""#);
        assert!(report.payloads.is_empty());
        assert!(report.incomplete);
        // Completed findings survive an unparsable tail.
        let report = extract_inline_report(
            "/usr/bin/python3 -c \"print(1)\"; /usr/bin/python3 -c \"print(2)",
        );
        assert_eq!(
            report.payloads,
            vec![("print(1)".to_owned(), Language::Python)]
        );
        assert!(report.incomplete);
        // A complete parse reports no degradation.
        let report = extract_inline_report(r#"/usr/bin/python3 -c "print(1)""#);
        assert_eq!(
            report.payloads,
            vec![("print(1)".to_owned(), Language::Python)]
        );
        assert!(!report.incomplete);
    }

    #[test]
    fn overlapping_path_repetition_is_bounded() {
        // Segments contain no `/`, so a long path without an interpreter fails
        // fast instead of exploring exponentially many partitions; the test
        // itself would not finish under the old overlapping group.
        let no_interpreter = vec!["x"; 48].join("/");
        assert!(extract_inline_payloads(&no_interpreter).is_empty());
        let trailing_segment = format!(" {} ", vec!["a"; 40].join("/"));
        assert!(extract_inline_payloads(&trailing_segment).is_empty());
        // Absolute and relative recognition survives the disjoint segments.
        let long_path = format!("{}/python3 -c 'print(1)'", vec!["x"; 48].join("/"));
        assert_eq!(
            extract_inline_payloads(&long_path),
            vec![("print(1)".to_owned(), Language::Python)]
        );
        assert_eq!(
            extract_inline_payloads(r"./python3 -c 'print(1)'"),
            vec![("print(1)".to_owned(), Language::Python)]
        );
        // Wrapper arity is looked up per option, so long chains stay linear
        // for both a hit and a miss.
        let chain = format!("sudo {}", vec!["-u user"; 500].join(" "));
        assert_eq!(
            extract_inline_payloads(&format!(r#"{chain} /usr/bin/python3 -c "print(1)""#)),
            vec![("print(1)".to_owned(), Language::Python)]
        );
        assert!(extract_inline_payloads(&format!("{chain} run")).is_empty());
    }

    #[test]
    fn large_benign_input_without_shell_calls_is_not_an_error() {
        // #11853 goes through the extractor path even when the input has no
        // shell calls; padding it past ~104 KiB used to fail with
        // EngineResource and drop every finding, so this must stay empty and
        // linear.
        let filler = "value = evaluate(expression)\nprint(result)\ntotal = sum(items)\n";
        let hit = "pickle.loads(blob)\n";
        for reps in [1674, 1675, 3000, 10000] {
            let code = format!("{hit}{}", filler.repeat(reps));
            assert_eq!(
                extract_python_shell_commands(&code),
                Vec::<&str>::new(),
                "len={}",
                code.len()
            );
        }
    }
}
