//! Inline interpreter-call extraction for Bash commands.
//!
//! A direct port of V1's `code_extractor.py`. A Bash command may carry a nested
//! snippet in a different language, as in `python3 -c '...'`. Extraction pulls
//! that snippet out and reports the language it is written in, so the scanner
//! can load the right rule set before matching. The pattern, its group layout
//! and the interpreter tables are those of V1.

use std::borrow::Cow;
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

/// Matches `[uv run [options]] <interpreter> -c '<code>'`.
///
/// Group 1 is the interpreter name, group 2 the opening quote, group 3 the
/// escape-aware quoted code. The `(?s)` prefix is V1's `re.DOTALL`, letting the
/// snippet span newlines. The pattern is a fixed literal, so compilation cannot
/// fail.
fn inline_regex() -> &'static Regex {
    static INLINE: OnceLock<Regex> = OnceLock::new();
    INLINE.get_or_init(|| {
        Regex::new(concat!(
            r"(?s)",
            r"(?:^|\s)",
            r"(?:uv\s+run\s+(?:--\w[\w-]*(?:\s+\S+)?\s+)*)?",
            r"(bash|sh|zsh|python3?)\s+",
            r"-c\s+",
            r#"(["'])((?:\\.|(?!\2).)*)\2"#,
        ))
        .expect("inline extraction pattern is a valid regex")
    })
}

#[derive(Copy, Clone, PartialEq, Eq)]
enum BashQuote {
    None,
    Single,
    Double,
    AnsiC,
}

/// Removes POSIX Bash `\<LF>` / `\<CRLF>` line continuations outside single
/// quotes and `#` comments before inline-interpreter extraction.
///
/// Single-quoted payloads stay literal (preserving Python `\<LF>` inside
/// `'...'`), escape pairs (`\\<newline>`) are consumed atomically, ANSI-C
/// `$'...'` quotes (including openers split across `\<LF>` / `\<CRLF>`) track
/// escapes without desyncing following commands, and `#` comments terminate at
/// literal newlines so subsequent lines remain scannable.
///
/// Known limitation: quote state is not tracked inside heredoc bodies (`<<EOF`),
/// so an unmatched apostrophe inside a heredoc can prevent folding a later
/// continuation (tracked for follow-up alongside heredoc-aware lexing).
fn ansi_c_quote_body_start(command: &str, mut cursor: usize) -> Option<usize> {
    while cursor < command.len() {
        if command[cursor..].starts_with("\\\n") {
            cursor += 2;
        } else if command[cursor..].starts_with("\\\r\n") {
            cursor += 3;
        } else {
            break;
        }
    }
    command[cursor..].starts_with('\'').then_some(cursor + 1)
}

fn normalize_bash_continuations_for_extract(command: &str) -> Cow<'_, str> {
    if !command.contains("\\\n") && !command.contains("\\\r\n") {
        return Cow::Borrowed(command);
    }

    let mut result = String::with_capacity(command.len());
    let mut quote = BashQuote::None;
    let mut at_word_start = true;
    let mut index = 0;

    while index < command.len() {
        let Some(ch) = command[index..].chars().next() else {
            break;
        };
        let next_index = index + ch.len_utf8();

        if quote == BashQuote::AnsiC {
            if ch == '\\'
                && let Some(escaped) = command[next_index..].chars().next()
            {
                let pair_end = next_index + escaped.len_utf8();
                result.push_str(&command[index..pair_end]);
                index = pair_end;
                continue;
            }
            if ch == '\'' {
                quote = BashQuote::None;
            }
            result.push(ch);
            index = next_index;
            continue;
        }

        if ch == '\\' && quote != BashQuote::Single && next_index < command.len() {
            if command[next_index..].starts_with('\n') {
                index = next_index + 1;
                continue;
            }
            if command[next_index..].starts_with("\r\n") {
                index = next_index + 2;
                continue;
            }
            if let Some(escaped) = command[next_index..].chars().next() {
                let pair_end = next_index + escaped.len_utf8();
                result.push_str(&command[index..pair_end]);
                at_word_start = false;
                index = pair_end;
                continue;
            }
        }

        if quote == BashQuote::None && ch == '#' && at_word_start {
            match command[index..].find('\n') {
                None => {
                    result.push_str(&command[index..]);
                    break;
                }
                Some(rel) => {
                    let line_end = index + rel + 1;
                    result.push_str(&command[index..line_end]);
                    at_word_start = true;
                    index = line_end;
                    continue;
                }
            }
        }

        if quote == BashQuote::None
            && ch == '$'
            && let Some(body_start) = ansi_c_quote_body_start(command, next_index)
        {
            quote = BashQuote::AnsiC;
            result.push_str("$'");
            at_word_start = false;
            index = body_start;
            continue;
        }

        if (quote == BashQuote::Single && ch == '\'') || (quote == BashQuote::Double && ch == '"') {
            quote = BashQuote::None;
        } else if quote == BashQuote::None {
            if ch == '\'' {
                quote = BashQuote::Single;
            } else if ch == '"' {
                quote = BashQuote::Double;
            }
            at_word_start = ch.is_whitespace() || matches!(ch, ';' | '|' | '&' | '(' | ')');
        }
        result.push(ch);
        index = next_index;
    }

    Cow::Owned(result)
}

/// Extracts inline code from a shell command string.
///
/// Returns the snippet and the language it should be scanned as, or `None` when
/// the command carries no recognised interpreter call. A match whose
/// interpreter is outside both tables also yields `None`, exactly as V1: the
/// pattern can only capture the listed interpreters, so this is unreachable
/// today and stays defensive rather than becoming an error.
///
/// Returns the first matching payload; the scanner also scans the complete Bash input.
pub fn extract_inline_code(command: &str) -> Option<(String, Language)> {
    let normalized = normalize_bash_continuations_for_extract(command);
    // The pattern is a fixed literal; a backtracking failure here would be a
    // catastrophic-input problem, and returning `None` degrades to scanning the
    // original command rather than propagating an error the caller cannot act on.
    let captures = inline_regex()
        .captures(normalized.as_ref())
        .ok()
        .flatten()?;
    let interpreter = captures.get(1)?.as_str();
    let code = captures.get(3)?.as_str().to_owned();
    if SHELL_INTERPRETERS.contains(&interpreter) {
        Some((code, Language::Bash))
    } else if PYTHON_INTERPRETERS.contains(&interpreter) {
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
    fn bash_continuations_do_not_bypass_inline_extraction() {
        let cases = [
            (
                "python3 \\\n-c 'import os; os.system(\"id\")'",
                "import os; os.system(\"id\")",
                Language::Python,
            ),
            (
                "py\\\nthon3 \\\r\n-c \"import os; os.sys\\\ntem('id')\"",
                "import os; os.system('id')",
                Language::Python,
            ),
            (
                "uv \\\nrun --with pkg \\\npython3 -c 'print(1)'",
                "print(1)",
                Language::Python,
            ),
            (
                "ba\\\nsh \\\n-c 'cat /etc/shadow'",
                "cat /etc/shadow",
                Language::Bash,
            ),
            (
                "# note \\\npython3 \\\n-c 'open(\"/etc/shadow\")'",
                "open(\"/etc/shadow\")",
                Language::Python,
            ),
            (
                "echo $'a\\'b'; python3 \\\n-c 'import os'",
                "import os",
                Language::Python,
            ),
            (
                "echo $\\\n'a\\'b'; python3 \\\n-c 'import os'",
                "import os",
                Language::Python,
            ),
            (
                "echo $\\\r\n'a\\'b'; python3 \\\r\n-c 'import os'",
                "import os",
                Language::Python,
            ),
            (
                "python3 \\\r\n-c \"import os; os.sys\\\r\ntem('id')\"",
                "import os; os.system('id')",
                Language::Python,
            ),
            ("python3 -c\\\n 'print(1)'", "print(1)", Language::Python),
            (
                "python3 \\\n-c \"print('中\\\n文')\"",
                "print('中文')",
                Language::Python,
            ),
        ];
        for (cmd, expected_code, expected_lang) in cases {
            assert_eq!(
                extract_inline_code(cmd),
                Some((expected_code.to_owned(), expected_lang)),
                "cmd={cmd:?}"
            );
        }
        assert_eq!(
            normalize_bash_continuations_for_extract("echo \\中\\\n文"),
            "echo \\中文"
        );
        assert!(matches!(
            normalize_bash_continuations_for_extract("python3 -c 'print(1)'"),
            Cow::Borrowed(_)
        ));
    }

    #[test]
    fn single_quoted_continuations_stay_literal_in_inline_extraction() {
        assert_eq!(
            extract_inline_code("python3 \\\n-c 'x = 1 + \\\n2'"),
            Some(("x = 1 + \\\n2".to_owned(), Language::Python))
        );
        assert_eq!(extract_inline_code("echo 'python3 \\\n-c \"ok\"'"), None);
    }

    #[test]
    fn scan_detects_continuation_split_inline_python_payload() {
        let result = crate::scan(
            "python3 \\\n-c 'open(\"/etc/shadow\")'",
            Language::Bash,
            None,
            "regex",
        );
        assert!(result.ok);
        assert_eq!(result.language, Language::Python);
        assert!(!result.findings.is_empty());
    }
}
