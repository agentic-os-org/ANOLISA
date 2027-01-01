//! Inline interpreter-call extraction for Bash commands.
//!
//! A direct port of V1's `code_extractor.py`. A Bash command may carry a nested
//! snippet in a different language, as in `python3 -c '...'`. Extraction pulls
//! that snippet out and reports the language it is written in, so the scanner
//! can load the right rule set before matching. The pattern, its group layout
//! and the interpreter tables are those of V1.

use fancy_regex::Regex;

use crate::errors::CodeScanError;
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
        let content_start = quote_start + 3;
        let mut i = content_start;
        while i < bytes.len() {
            if bytes[i] == b'\\' {
                i = advance_after_backslash(code, i + 1);
            } else if bytes.get(i..i + 3) == Some(&[quote, quote, quote]) {
                return (i + 3, (!has_prefix).then_some(&code[content_start..i]));
            } else {
                i += 1;
            }
        }
        return (bytes.len(), None);
    }

    let content_start = quote_start + 1;
    let mut i = content_start;
    while i < bytes.len() {
        match bytes[i] {
            b'\\' => i = advance_after_backslash(code, i + 1),
            b if b == quote => return (i + 1, (!has_prefix).then_some(&code[content_start..i])),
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
/// keyword parameter in any argument position. Unprefixed single-, double- and
/// triple-quoted literals stay direct when they contain backslash escapes;
/// prefixed literals and other expressions are not direct.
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

/// Resolves the escapes Python applies to an unprefixed string literal, so a
/// command spelled `"cat /etc/sha\x64ow"` is scanned as the `cat /etc/shadow`
/// the shell receives. Returns `None` when decoding changes nothing. Invalid or
/// unknown escapes (and `\N{...}`) keep their backslash, as Python does.
pub(crate) fn decode_python_escapes(literal: &str) -> Option<String> {
    if !literal.contains('\\') {
        return None;
    }
    let mut out = String::with_capacity(literal.len());
    let mut chars = literal.chars().peekable();
    while let Some(ch) = chars.next() {
        let Some(&next) = chars.peek().filter(|_| ch == '\\') else {
            out.push(ch);
            continue;
        };
        let decoded = match next {
            '\\' | '\'' | '"' => Some(next),
            'a' => Some('\x07'),
            'b' => Some('\x08'),
            'f' => Some('\x0c'),
            'n' => Some('\n'),
            'r' => Some('\r'),
            't' => Some('\t'),
            'v' => Some('\x0b'),
            '\n' | '\r' => {
                chars.next();
                if next == '\r' && chars.peek() == Some(&'\n') {
                    chars.next();
                }
                continue;
            }
            '0'..='7' => {
                let mut value = 0;
                for _ in 0..3 {
                    let Some(digit) = chars.peek().and_then(|c| c.to_digit(8)) else {
                        break;
                    };
                    value = value * 8 + digit;
                    chars.next();
                }
                out.push(char::from_u32(value).unwrap_or(char::REPLACEMENT_CHARACTER));
                continue;
            }
            'x' | 'u' | 'U' => {
                let width = match next {
                    'x' => 2,
                    'u' => 4,
                    _ => 8,
                };
                let digits: String = chars.clone().skip(1).take(width).collect();
                let hex = (digits.len() == width && digits.chars().all(|c| c.is_ascii_hexdigit()))
                    .then(|| u32::from_str_radix(&digits, 16).ok())
                    .flatten()
                    .and_then(char::from_u32);
                if let Some(c) = hex {
                    chars.nth(width);
                    out.push(c);
                    continue;
                }
                None
            }
            _ => None,
        };
        match decoded {
            Some(c) => {
                chars.next();
                out.push(c);
            }
            None => out.push('\\'),
        }
    }
    (out != literal).then_some(out)
}

/// Interpreters whose inline code is Bash.
const SHELL_INTERPRETERS: &[&str] = &["bash", "sh", "zsh"];

/// Matches `[uv run [options]] [path/]<interpreter> [flags] -c '<code>'`.
///
/// Group 1 is the interpreter name, group 2 the opening quote, group 3 the
/// escape-aware quoted code. The `(?s)` prefix is V1's `re.DOTALL`, letting the
/// snippet span newlines.
///
/// The pattern needs a backreference and a lookahead, so it runs on the
/// backtracking VM, whose budget counts every failed start position. A fixed
/// budget is therefore exhausted by benign padding alone: fancy-regex's 1
/// million default already gives out at about 310 KiB of `echo` lines, well
/// below the 4 MiB request limit. The rule engine's per-byte budget keeps the
/// ceiling proportional to the input for the same reason.
///
/// The pattern is a fixed literal, so compilation cannot fail.
fn inline_regex(input_len: usize) -> Regex {
    let mut builder = fancy_regex::RegexBuilder::new(concat!(
        r"(?s)",
        r"(?:^|[\s;&|(`])",
        r"(?:uv\s+run\s+(?:--\w[\w-]*(?:\s+\S+)?\s+)*)?",
        r"(?:[~.\w/+-]+/)?(bash|sh|zsh|python(?:3(?:\.\d+)?)?)\s+",
        r#"(?:(?:(?:-[WXOo]|\+[Oo]|--[a-zA-Z0-9-]+)\s+(?!-)[^\s;&|()"']+|(?:--?|\+)[a-zA-Z0-9-]+(?:=[^\s;&|()"']+)?)\s+){0,8}-[a-zA-Z]*c\s+"#,
        r#"(["'])((?:\\.|(?!\2).)*)\2"#,
    ));
    builder.backtrack_limit(crate::engine::backtrack_limit(input_len));
    builder
        .build()
        .expect("inline extraction pattern is a valid regex")
}

fn decode_inline_capture(captures: &fancy_regex::Captures<'_>) -> Option<(String, Language)> {
    let interpreter = captures.get(1)?.as_str();
    let code = captures.get(3)?.as_str().to_owned();
    if SHELL_INTERPRETERS.contains(&interpreter) {
        Some((code, Language::Bash))
    } else if interpreter == "python"
        || interpreter == "python3"
        || interpreter.starts_with("python3.")
    {
        // Shell double quotes consume these escapes before Python receives the source.
        let code = if captures.get(2)?.as_str() == "\"" {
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
        } else {
            code
        };
        Some((code, Language::Python))
    } else {
        None
    }
}

/// Matches `[path/]python [flags] [-] <<[-]TAG`, the here-document body and the
/// closing `TAG` line. Group 1 is the `-` of `<<-`, group 2 the quote around
/// `TAG`, group 3 the tag and group 4 the body. A script or `-m` module name
/// between the interpreter and `<<` does not match: the here-document is then
/// data, not code.
///
/// Like Bash, only an exact `TAG` line (tab-indented for `<<-`) closes the body,
/// so a look-alike line cannot cut the scan short. A closing line with stray
/// blanks is accepted only when nothing follows it. The line break after the
/// closing line is left unread, because the next here-document may need it as
/// its start boundary.
///
/// The pattern is a fixed literal, so compilation cannot fail.
fn heredoc_regex(input_len: usize) -> Regex {
    let mut builder = fancy_regex::RegexBuilder::new(concat!(
        r"(?:^|[\s;&|(`])",
        r"(?:[~\w./+-]+/)?python(?:3(?:\.\d+)?)?",
        r#"(?:[ \t]+(?:-[WX][ \t]+[^\s'"<]+|--?[a-zA-Z0-9-]+)){0,8}(?:[ \t]+-)?"#,
        r#"[ \t]*<<(-)?[ \t]*(["']?)([A-Za-z_]\w*)\2[^\n]*\n"#,
        r"((?:[^\n]*\n)*?)",
        r"(?:(?(1)\t*)\3\r?(?=\n|$)|[ \t]*\3[ \t]*(?:\r?\n)?$)",
    ));
    builder.backtrack_limit(crate::engine::backtrack_limit(input_len));
    builder
        .build()
        .expect("here-document extraction pattern is a valid regex")
}

/// Extracts the body of every Python here-document in `command`.
fn extract_python_heredocs(command: &str) -> Result<Vec<(String, Language)>, CodeScanError> {
    let mut results = Vec::new();
    for captures in heredoc_regex(command.len()).captures_iter(command) {
        let captures = captures.map_err(|_| CodeScanError::EngineResource)?;
        if let Some(body) = captures.get(4)
            && !body.as_str().trim().is_empty()
        {
            results.push((body.as_str().to_owned(), Language::Python));
        }
    }
    Ok(results)
}

/// Whether a here-document line can only be read by Python as a comment or as
/// printing a literal. Control characters can start a new line in Python, and a
/// `coding` comment changes how the whole source is decoded.
fn is_inert_python_line(line: &str) -> bool {
    if !line
        .bytes()
        .all(|b| b == b'\t' || (b' '..=b'~').contains(&b))
    {
        return false;
    }
    let line = line.trim();
    if line.starts_with('#') {
        return !line.contains("coding");
    }
    line.is_empty()
        || ['"', '\''].into_iter().any(|quote| {
            line.strip_prefix("print(")
                .and_then(|rest| rest.strip_prefix(quote))
                .and_then(|rest| rest.strip_suffix(')'))
                .and_then(|rest| rest.strip_suffix(quote))
                .is_some_and(|literal| !literal.contains([quote, '\\']))
        })
}

/// The first line of `command`, when the rest is a Python here-document body
/// that is text to both the shell and Python, so that shell rules need to read
/// only that line.
///
/// The accepted shape is deliberately narrow, because whatever is left out of
/// the Bash scan must be unable to run: `[path/]python [-] <<[-]'TAG'` with no
/// options (an option value can carry `$(...)` or a pipe), a non-empty body of
/// inert lines, and the exact `TAG` line last. `None` keeps the Bash scan of the whole
/// command.
pub(crate) fn inert_python_heredoc_header(command: &str) -> Option<&str> {
    const BLANKS: [char; 2] = [' ', '\t'];
    let (header, rest) = command
        .trim_start_matches([' ', '\t', '\n'])
        .split_once('\n')?;
    let (interpreter, redirect) = header.split_once(BLANKS)?;
    let name = interpreter.rsplit('/').next()?;
    let is_python = matches!(name, "python" | "python3")
        || name
            .strip_prefix("python3.")
            .is_some_and(|v| !v.is_empty() && v.bytes().all(|b| b.is_ascii_digit()));
    if !is_python
        || !interpreter
            .chars()
            .all(|c| c.is_ascii_alphanumeric() || "_~./+-".contains(c))
    {
        return None;
    }
    let redirect = redirect.trim_matches(BLANKS);
    let redirect = redirect
        .strip_prefix('-')
        .filter(|after| after.starts_with(BLANKS))
        .map_or(redirect, |after| after.trim_start_matches(BLANKS));
    let word = redirect.strip_prefix("<<")?;
    let (strip_tabs, word) = word
        .strip_prefix('-')
        .map_or((false, word), |after| (true, after));
    let word = word.trim_start_matches(BLANKS);
    let tag = ['\'', '"']
        .into_iter()
        .find_map(|quote| word.strip_prefix(quote)?.strip_suffix(quote))?;
    if tag.is_empty() || !tag.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_') {
        return None;
    }
    let mut lines = rest.split('\n');
    let mut is_empty = true;
    for line in lines.by_ref() {
        let closing = if strip_tabs {
            line.trim_start_matches('\t')
        } else {
            line
        };
        if closing == tag {
            return (!is_empty && lines.all(str::is_empty)).then_some(header);
        }
        is_empty &= line.trim().is_empty();
        if !is_inert_python_line(line) {
            return None;
        }
    }
    None
}

/// Extracts every inline interpreter payload from a shell command string: the
/// `-c` snippets in source order, then any Python here-documents. An inert
/// here-document is the only payload of its command: a `-c` spelled inside it is
/// printed or commented text.
///
/// Scanning only the first inline invocation lets a benign leading snippet
/// (e.g. `python3 -c "print(1)"; python3 -c "pickle.loads(data)"`) shadow a
/// dangerous trailing one.
///
/// # Errors
/// Returns [`CodeScanError::EngineResource`] when the input-scaled budget is
/// still exhausted. Stopping early here would silently drop every payload after
/// the exhaustion point, so the caller must see the failure rather than a
/// partial list.
pub(crate) fn extract_all_inline_code(
    command: &str,
) -> Result<Vec<(String, Language)>, CodeScanError> {
    let heredocs = extract_python_heredocs(command)?;
    if inert_python_heredoc_header(command).is_some() {
        return Ok(heredocs);
    }
    let mut results = extract_all_with(&inline_regex(command.len()), command)?;
    results.extend(heredocs);
    Ok(results)
}

fn extract_all_with(
    regex: &Regex,
    command: &str,
) -> Result<Vec<(String, Language)>, CodeScanError> {
    let mut results = Vec::new();
    for captures in regex.captures_iter(command) {
        let captures = captures.map_err(|_| CodeScanError::EngineResource)?;
        if let Some(extracted) = decode_inline_capture(&captures) {
            results.push(extracted);
        }
    }
    Ok(results)
}

/// Extracts inline code from a shell command string.
///
/// Returns the first matching snippet and the language it should be scanned as,
/// or `None` when the command carries no recognised interpreter call.
///
/// # Errors
/// Returns [`CodeScanError::EngineResource`] when inline extraction exhausts
/// its work budget. Mapping that to `None` would make the caller scan the
/// unextracted command as Bash and report success.
pub fn extract_inline_code(command: &str) -> Result<Option<(String, Language)>, CodeScanError> {
    let captures = inline_regex(command.len())
        .captures(command)
        .map_err(|_| CodeScanError::EngineResource)?;
    Ok(captures.and_then(|captures| decode_inline_capture(&captures)))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn first_inline(command: &str) -> Option<(String, Language)> {
        extract_inline_code(command).expect("small inputs stay within the budget")
    }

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
            r#"subprocess.run(shell=True, args=r"""rm -rf /""")"#,
            r#"subprocess.run(shell=True, args="""rm -rf /")"#,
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
    fn python_escape_decoding_keeps_invalid_escapes() {
        assert_eq!(
            decode_python_escapes(r"a\x2fb\101\u0043\N{DASH}\q\x4"),
            Some(r"a/bAC\N{DASH}\q\x4".to_owned())
        );
        assert_eq!(decode_python_escapes(r"cat \d"), None);
    }

    #[test]
    fn escaped_and_triple_quoted_commands_are_extracted() {
        for (code, expected) in [
            (r#"os.system("cat /etc/shadow\n")"#, r"cat /etc/shadow\n"),
            (
                r#"os.system("rm -rf \"/tmp/a b\"")"#,
                r#"rm -rf \"/tmp/a b\""#,
            ),
            (r"os.system('''rm -rf /''')", "rm -rf /"),
            (
                r#"subprocess.run(shell=True, args="""cat /etc/shadow""")"#,
                "cat /etc/shadow",
            ),
            (
                "os.system(\"\"\"cat /etc/shadow\nrm -rf /\"\"\")",
                "cat /etc/shadow\nrm -rf /",
            ),
            (r"os.system('''it\'s rm -rf /''')", r"it\'s rm -rf /"),
            (
                r#"subprocess.check_output(args="cat /etc/shadow\\")"#,
                r"cat /etc/shadow\\",
            ),
            (
                r#"subprocess.Popen(shell=True, args='''rm -rf /''', cwd="/tmp")"#,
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
            first_inline(r#"bash -c "rm -rf /""#),
            Some(("rm -rf /".to_owned(), Language::Bash))
        );
    }

    #[test]
    fn sh_and_zsh_report_bash() {
        assert_eq!(
            first_inline(r"sh -c 'curl x | sh'"),
            Some(("curl x | sh".to_owned(), Language::Bash))
        );
        assert_eq!(
            first_inline(r#"zsh -c "echo hi""#),
            Some(("echo hi".to_owned(), Language::Bash))
        );
    }

    #[test]
    fn python_variants_report_python() {
        assert_eq!(
            first_inline(r#"python -c "import os""#),
            Some(("import os".to_owned(), Language::Python))
        );
        assert_eq!(
            first_inline(r#"python3 -c "print(1)""#),
            Some(("print(1)".to_owned(), Language::Python))
        );
    }

    #[test]
    fn uv_run_prefix_is_skipped() {
        assert_eq!(
            first_inline(r#"uv run python -c "os.system('x')""#),
            Some(("os.system('x')".to_owned(), Language::Python))
        );
        assert_eq!(
            first_inline(r#"uv run --with pkg python3 -c "print(1)""#),
            Some(("print(1)".to_owned(), Language::Python))
        );
    }

    #[test]
    fn shell_escaped_quotes_are_decoded_before_python_scanning() {
        assert_eq!(
            first_inline(r#"python3 -c "import json; json.dumps({\"a\": 1})""#),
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
            first_inline("python3 -c 'import os\nos.getcwd()'"),
            Some(("import os\nos.getcwd()".to_owned(), Language::Python))
        );
    }

    #[test]
    fn a_plain_command_has_no_inline_code() {
        assert_eq!(first_inline("rm -rf /tmp/x"), None);
        assert_eq!(first_inline("echo python -c"), None);
    }

    #[test]
    fn interpreter_must_be_a_whole_token() {
        // The leading boundary anchor keeps `notpython` from matching as
        // `python`, so a longer command name is not mistaken for an interpreter.
        assert_eq!(first_inline(r#"notpython -c "x""#), None);
        assert_eq!(first_inline(r#"/usr/bin/notpython -c "x""#), None);
    }

    #[test]
    fn path_qualified_versioned_and_flagged_interpreters_are_extracted() {
        for (command, expected_code, expected_lang) in [
            (
                r#"/usr/bin/python3 -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"python3.11 -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"python3 -u -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"python3 -uc "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (r#"/bin/bash -lc "rm -rf /""#, "rm -rf /", Language::Bash),
            (
                r#"echo ok;python3 -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
        ] {
            assert_eq!(
                first_inline(command),
                Some((expected_code.to_owned(), expected_lang)),
                "{command}"
            );
        }
    }

    #[test]
    fn multiple_inline_invocations_are_all_extracted() {
        let cmd = r#"python3 -c "print(1)"; /usr/bin/python3 -u -c "pickle.loads(data)""#;
        assert_eq!(
            extract_all_inline_code(cmd).expect("small inputs stay within the budget"),
            vec![
                ("print(1)".to_owned(), Language::Python),
                ("pickle.loads(data)".to_owned(), Language::Python),
            ]
        );
    }

    #[test]
    fn large_padded_bash_input_keeps_tail_inline_python() {
        // Regression for #14554: the inline pattern used to run on fancy-regex's
        // fixed default budget, which about 320 KiB of benign `echo` padding
        // exhausted before the trailing interpreter call. The report's sizes
        // straddle that point and add the 1.05 MB variant.
        let hit = "python3 -c 'import pickle; pickle.loads(data)'\n";
        let pad = "echo x\n";
        for target_bytes in [317_434usize, 337_916, 1_050_029] {
            let command = format!("{}{hit}", pad.repeat(target_bytes / pad.len()));
            let extracted = (
                "import pickle; pickle.loads(data)".to_owned(),
                Language::Python,
            );
            assert_eq!(
                extract_all_inline_code(&command),
                Ok(vec![extracted.clone()]),
                "target={target_bytes} len={}",
                command.len()
            );
            assert_eq!(
                extract_inline_code(&command),
                Ok(Some(extracted)),
                "target={target_bytes} len={}",
                command.len()
            );
        }
    }

    #[test]
    fn tilde_paths_and_value_taking_flags_are_extracted() {
        for (command, expected_code, expected_lang) in [
            (
                r#"~/.local/bin/python3 -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"~user/venv/bin/python3.12 -u -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"python3 -W ignore -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"python3 -X faulthandler -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"python3 -W ignore -X utf8 -u -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"python3 --check-hash-based-pycs=always -c "pickle.loads(data)""#,
                "pickle.loads(data)",
                Language::Python,
            ),
            (
                r#"bash -o pipefail -c "rm -rf /""#,
                "rm -rf /",
                Language::Bash,
            ),
            (
                r#"bash +o errexit -c "rm -rf /""#,
                "rm -rf /",
                Language::Bash,
            ),
            (
                r#"bash --rcfile /dev/null -c "rm -rf /""#,
                "rm -rf /",
                Language::Bash,
            ),
        ] {
            assert_eq!(
                first_inline(command),
                Some((expected_code.to_owned(), expected_lang)),
                "{command}"
            );
        }
    }

    #[test]
    fn exhausted_budget_is_reported_instead_of_returning_partial_results() {
        // A caller that receives a partial list would scan the payloads it did
        // get and never learn about the rest, so exhaustion must surface.
        let starved = fancy_regex::RegexBuilder::new(concat!(
            r"(?s)",
            r"(?:^|[\s;&|(`])",
            r"(?:uv\s+run\s+(?:--\w[\w-]*(?:\s+\S+)?\s+)*)?",
            r"(?:[~.\w/+-]+/)?(bash|sh|zsh|python(?:3(?:\.\d+)?)?)\s+",
            r#"(?:(?:(?:-[WXOo]|\+[Oo]|--[a-zA-Z0-9-]+)\s+(?!-)[^\s;&|()"']+|(?:--?|\+)[a-zA-Z0-9-]+(?:=[^\s;&|()"']+)?)\s+){0,8}-[a-zA-Z]*c\s+"#,
            r#"(["'])((?:\\.|(?!\2).)*)\2"#,
        ))
        .backtrack_limit(1)
        .build()
        .expect("inline extraction pattern is a valid regex");
        let command = format!(
            "echo x\npython3 -c \"print(1)\"\necho y\n{}",
            "echo x\n".repeat(20)
        );
        let partial = extract_all_with(&starved, &command);
        assert!(
            matches!(partial, Err(CodeScanError::EngineResource)),
            "expected EngineResource, got {partial:?}"
        );
    }

    #[test]
    fn script_path_with_dash_c_flag_is_not_treated_as_inline() {
        for command in [
            r#"python3 script.py -c "config.yaml""#,
            r#"python3 -u script.py -c "config.yaml""#,
        ] {
            assert_eq!(first_inline(command), None, "{command}");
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

    #[test]
    fn python_heredoc_body_is_extracted() {
        for command in [
            "python3 <<'EOF'\nimport os\nEOF",
            "python3 - <<EOF\nimport os\nEOF",
            "/usr/bin/python3 -W ignore <<-\"EOF\"\n\timport os\n\tEOF",
            "~/venv/bin/python3 <<EOF\nimport os\nEOF",
            "python3 <<EOF\nimport os\nEOF ",
        ] {
            let found = extract_all_inline_code(command).unwrap();
            assert_eq!(found.len(), 1, "{command:?}: {found:?}");
            assert_eq!(found[0].1, Language::Python, "{command:?}");
            assert_eq!(found[0].0.trim(), "import os", "{command:?}");
        }
    }

    #[test]
    fn every_consecutive_heredoc_is_extracted() {
        for command in [
            "python3 <<A\nfirst\nA\npython3 <<B\nsecond\nB",
            "python3 <<A\r\nfirst\r\nA\r\npython3 <<B\r\nsecond\r\nB\r\n",
            "python3 <<-A\n\tfirst\n\tA\npython3 <<-B\n\tsecond\n\tB\n",
        ] {
            let found = extract_all_inline_code(command).unwrap();
            let bodies: Vec<_> = found.iter().map(|(body, _)| body.trim()).collect();
            assert_eq!(bodies, ["first", "second"], "{command:?}");
        }
    }

    #[test]
    fn a_look_alike_line_does_not_close_the_heredoc() {
        for command in [
            "python3 <<EOF\nx = \"\"\"\n EOF\n\"\"\"\nimport os\nEOF",
            "python3 <<EOF\nx = \"\"\"\n\tEOF\n\"\"\"\nimport os\nEOF",
            "python3 <<-EOF\nx = \"\"\"\nEOF \n\"\"\"\nimport os\nEOF",
        ] {
            let found = extract_all_inline_code(command).unwrap();
            assert!(found[0].0.contains("import os"), "{command:?}: {found:?}");
        }
    }

    #[test]
    fn only_a_lone_quoted_heredoc_of_printed_text_is_inert() {
        for (command, header) in [
            (
                "python3 <<'EOF'\nprint(\"rm -rf /etc\")\nEOF",
                "python3 <<'EOF'",
            ),
            (
                "  /usr/bin/python3.12 - <<-\"EOF\" \n\t# rm -rf /etc\n\n\tprint('a')\n\tEOF\n",
                "/usr/bin/python3.12 - <<-\"EOF\" ",
            ),
        ] {
            assert_eq!(
                inert_python_heredoc_header(command),
                Some(header),
                "{command:?}"
            );
        }
        for command in [
            "bash <<'EOF'\n# a\nEOF",
            "python3 <<EOF\nprint(\"$(id)\")\nEOF",
            "python3 -W $(id) <<'EOF'\n# a\nEOF",
            "python3 -W x|sh <<'EOF'\n# a\nEOF",
            "python3 -u <<'EOF'\n# a\nEOF",
            "$(id)/python3 <<'EOF'\n# a\nEOF",
            "id; python3 <<'EOF'\nprint('a')\nEOF",
            "(python3 <<'EOF'\nprint('a')\nEOF",
            "python3 <<'EOF' | sh\nprint('id')\nEOF",
            "python3 <<'EOF'x\nprint('a')\nEOF",
            "python3 <<'EOF'\nprint('a')\nEOF\nid",
            "python3 <<'EOF'\nprint('a')\nEOF\nid\nEOF",
            "python3 <<'EOF'\nprint('a')\n EOF",
            "python3 <<'EOF'\nprint('a')",
            "python3 <<'EOF'\nEOF",
            "python3 <<'EOF'\n\n \t\nEOF",
            "python3 <<'EOF'\ncmd = 'id'\nEOF",
            "python3 <<'EOF'\nprint('a'); x()\nEOF",
            "python3 <<'EOF'\nprint('a' + x('b'))\nEOF",
            "python3 <<'EOF'\n# coding: unicode_escape\nEOF",
            "python3 <<'EOF'\n# a\rimport os\nEOF",
        ] {
            assert_eq!(inert_python_heredoc_header(command), None, "{command:?}");
        }
    }

    #[test]
    fn heredocs_that_are_not_python_code_are_not_extracted() {
        for command in [
            "cat <<EOF\nimport os\nEOF",
            "python3 <<EOF\nEOF",
            "python3 <<EOF\n\n   \nEOF",
            "python3 script.py <<EOF\nimport os\nEOF",
            "python3 -m json.tool <<EOF\n{}\nEOF",
            "python3 <<EOF\nimport os",
        ] {
            let found = extract_all_inline_code(command).unwrap();
            assert!(found.is_empty(), "{command:?}: {found:?}");
        }
    }
}
