//! Inline interpreter-call extraction for Bash commands.
//!
//! A direct port of V1's `code_extractor.py`. A Bash command may carry a nested
//! snippet in a different language, as in `python3 -c '...'`. Extraction pulls
//! that snippet out and reports the language it is written in, so the scanner
//! can load the right rule set before matching. The pattern, its group layout
//! and the interpreter tables are those of V1.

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

/// Matches `[uv run [options]] [path/]<interpreter> [flags] -c '<code>'`.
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
            r"(?:^|[\s;&|(`])",
            r"(?:uv\s+run\s+(?:--\w[\w-]*(?:\s+\S+)?\s+)*)?",
            r"(?:[\w./+-]+/)?(bash|sh|zsh|python(?:3(?:\.\d+)?)?)\s+",
            r"(?:--?[a-zA-Z0-9-]+\s+){0,8}-[a-zA-Z]*c\s+",
            r#"(["'])((?:\\.|(?!\2).)*)\2"#,
        ))
        .expect("inline extraction pattern is a valid regex")
    })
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

/// Extracts every inline interpreter payload from a shell command string in
/// source order.
///
/// Scanning only the first inline invocation lets a benign leading snippet
/// (e.g. `python3 -c "print(1)"; python3 -c "pickle.loads(data)"`) shadow a
/// dangerous trailing one.
pub(crate) fn extract_all_inline_code(command: &str) -> Vec<(String, Language)> {
    let mut results = Vec::new();
    for captures in inline_regex().captures_iter(command) {
        let Ok(captures) = captures else {
            break;
        };
        if let Some(extracted) = decode_inline_capture(&captures) {
            results.push(extracted);
        }
    }
    results
}

/// Extracts inline code from a shell command string.
///
/// Returns the first matching snippet and the language it should be scanned as,
/// or `None` when the command carries no recognised interpreter call.
pub fn extract_inline_code(command: &str) -> Option<(String, Language)> {
    // The pattern is a fixed literal; a backtracking failure here would be a
    // catastrophic-input problem, and returning `None` degrades to scanning the
    // original command rather than propagating an error the caller cannot act on.
    let captures = inline_regex().captures(command).ok().flatten()?;
    decode_inline_capture(&captures)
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
        // The leading boundary anchor keeps `notpython` from matching as
        // `python`, so a longer command name is not mistaken for an interpreter.
        assert_eq!(extract_inline_code(r#"notpython -c "x""#), None);
        assert_eq!(extract_inline_code(r#"/usr/bin/notpython -c "x""#), None);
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
                extract_inline_code(command),
                Some((expected_code.to_owned(), expected_lang)),
                "{command}"
            );
        }
    }

    #[test]
    fn multiple_inline_invocations_are_all_extracted() {
        let cmd = r#"python3 -c "print(1)"; /usr/bin/python3 -u -c "pickle.loads(data)""#;
        assert_eq!(
            extract_all_inline_code(cmd),
            vec![
                ("print(1)".to_owned(), Language::Python),
                ("pickle.loads(data)".to_owned(), Language::Python),
            ]
        );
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
}
