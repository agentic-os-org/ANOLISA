//! Inline interpreter-call extraction for Bash commands.
//!
//! A direct port of V1's `code_extractor.py`. A Bash command may carry a nested
//! snippet in a different language, as in `python3 -c '...'`. Extraction pulls
//! that snippet out and reports the language it is written in, so the scanner
//! can load the right rule set before matching. The pattern, its group layout
//! and the interpreter tables are those of V1.

use std::borrow::Cow;
use std::sync::OnceLock;

use fancy_regex::{Regex, RegexBuilder};

use crate::errors::CodeScanError;
use crate::rules::Language;

const PYTHON_SHELL_COMMAND_ARGUMENTS: &[(&str, &str)] = &[
    ("os.system", "command"),
    ("os.popen", "cmd"),
    ("subprocess.run", "args"),
    ("subprocess.call", "args"),
    ("subprocess.check_call", "args"),
    ("subprocess.check_output", "args"),
    ("subprocess.Popen", "args"),
    ("subprocess.getoutput", "cmd"),
    ("subprocess.getstatusoutput", "cmd"),
];

pub(crate) fn extract_python_shell_commands(code: &str) -> Result<Vec<&str>, CodeScanError> {
    let mut commands = Vec::new();
    for captures in python_shell_command_regex(code.len()).captures_iter(code) {
        let captures = captures.map_err(|_| CodeScanError::EngineResource)?;
        if let Some(command) = captures.name("double").or_else(|| captures.name("single")) {
            commands.push(command.as_str());
        }
    }
    Ok(commands)
}

/// Backtracking allowance for inline Python command extraction, in steps.
///
/// `fancy-regex`'s default budget exhausted at roughly 104 KiB of input, which
/// failed the whole scan and dropped every finding (the 1.4.0 regression in
/// #11853). The extraction pattern is heavier than any single scan rule and,
/// unlike the rule matcher, has no linear candidate prefilter, so its allowance
/// must grow with the input. Measured on the #11853 padding, the benign cost
/// stays under 8M steps through ~600 KiB and under 64M steps at the 4 MiB RPC
/// body bound, so a two-tier budget bounds work on the common (small, untrusted)
/// snippet while still clearing the largest accepted request. Compiled regexes
/// are cached per tier because building this pattern costs tens of milliseconds
/// and a scan must not recompile it.
const SMALL_INPUT_MAX_BYTES: usize = 512 * 1024;
const SMALL_INPUT_BACKTRACK_LIMIT: usize = 16_000_000;
const LARGE_INPUT_BACKTRACK_LIMIT: usize = 128_000_000;

fn python_shell_command_regex(input_len: usize) -> &'static Regex {
    fn compile(limit: usize) -> Regex {
        // Consume literals in atomic runs to avoid false call sites and per-character backtracking.
        let trivia = r"(?:\s|\#[^\n]*)*";
        let calls = PYTHON_SHELL_COMMAND_ARGUMENTS
            .iter()
            .map(|(callee, keyword)| {
                let callee = callee.replace('.', r"\.");
                format!(r"{callee}(?:[ \t\f]|\\\r?\n)*\({trivia}(?:{keyword}{trivia}={trivia})?")
            })
            .collect::<Vec<_>>()
            .join("|");
        let pattern = format!(
            concat!(
                r"(?s)(?<![\w.])(?:{calls})",
                r#"(?:"(?P<double>[^"\\\r\n]*)"|'(?P<single>[^'\\\r\n]*)')"#,
                r"{trivia}(?=[,)])",
                r"|\#[^\n]*",
                r#"|(?i:[rubf]{{0,2}})(?:"""(?>[^"\\]+|\\.|"(?!""))*(?:"""|\z)"#,
                r"|'''(?>[^'\\]+|\\.|'(?!''))*(?:'''|\z)",
                r#"|"(?>[^"\\]+|\\.)*(?:"|\z)|'(?>[^'\\]+|\\.)*(?:'|\z))"#,
            ),
            calls = calls,
            trivia = trivia,
        );
        RegexBuilder::new(&pattern)
            .backtrack_limit(limit)
            .build()
            .expect("Python command extraction pattern is a valid regex")
    }

    static SMALL: OnceLock<Regex> = OnceLock::new();
    static LARGE: OnceLock<Regex> = OnceLock::new();
    if input_len <= SMALL_INPUT_MAX_BYTES {
        SMALL.get_or_init(|| compile(SMALL_INPUT_BACKTRACK_LIMIT))
    } else {
        LARGE.get_or_init(|| compile(LARGE_INPUT_BACKTRACK_LIMIT))
    }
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
                extract_python_shell_commands(code).unwrap(),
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
        ] {
            assert!(
                extract_python_shell_commands(code).unwrap().is_empty(),
                "{code}"
            );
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
                extract_python_shell_commands(&code).unwrap(),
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
        // EngineResource and drop every finding, so this must stay `Ok`.
        let filler = "value = evaluate(expression)\nprint(result)\ntotal = sum(items)\n";
        let hit = "pickle.loads(blob)\n";
        for reps in [1674, 1675, 3000, 10000] {
            let code = format!("{hit}{}", filler.repeat(reps));
            assert_eq!(
                extract_python_shell_commands(&code).unwrap(),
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
