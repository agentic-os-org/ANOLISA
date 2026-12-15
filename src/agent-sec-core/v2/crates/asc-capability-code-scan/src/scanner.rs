//! Scan orchestration: the single entry point that turns code into a verdict.
//!
//! It validates input, scans Bash input alongside its inline interpreter payloads,
//! optionally narrows the rule set, runs the regex engine, and assembles a
//! [`ScanResult`]. Every failure is turned into an error result rather than
//! propagated, because the caller must always receive a verdict.

use std::borrow::Cow;
use std::time::Instant;

use crate::engine::run_regex_rules_for_inputs;
use crate::errors::CodeScanError;
use crate::extractor::{extract_inline_blocks, extract_python_shell_commands};
use crate::findings::{Finding, Verdict, build_summary, compute_verdict, merge_findings};
use crate::rules::{Language, load_rules};

/// Engine version reported in every result.
///
/// V1 reports the `agent-sec-cli` package version; the V2 scanner runs inside
/// the daemon, so it reports the daemon workspace version instead. The value
/// legitimately differs from V1 — the goldens only require it to be present and
/// not the literal `"unknown"`.
pub(crate) const ENGINE_VERSION: &str = env!("CARGO_PKG_VERSION");

/// The mode literal that selects the LLM engine.
///
/// Dispatch is exact-match: only `regex` and `llm` are served, and any other
/// value is rejected rather than falling through to regex.
const LLM_MODE: &str = "llm";

/// The mode literal that selects the regex engine.
const REGEX_MODE: &str = "regex";

/// Outcome of one scan, serialized to the wire contract V1 established.
///
/// Field order is the pydantic model's declaration order and is asserted by the
/// end-to-end goldens: `ok, verdict, summary, findings, language,
/// engine_version, elapsed_ms`. `serde_json` preserves struct field order and
/// leaves non-ASCII unescaped, so `desc_zh` stays raw UTF-8 as the goldens
/// require.
#[derive(Debug, Clone, PartialEq, Eq, serde::Serialize)]
pub struct ScanResult {
    /// Whether the scan itself succeeded; `false` only for an error result.
    pub ok: bool,
    /// Highest-severity outcome across findings, or [`Verdict::Error`].
    pub verdict: Verdict,
    /// Human-readable one-line summary; wording is part of the contract.
    pub summary: String,
    /// Matching rules in first-seen order, with overlapping scan results merged by rule id.
    pub findings: Vec<Finding>,
    /// Language the code was scanned as, after any inline rewrite.
    pub language: Language,
    /// Version of the engine that produced this result.
    pub engine_version: &'static str,
    /// Wall-clock scan duration in whole milliseconds.
    pub elapsed_ms: u64,
}

impl ScanResult {
    /// Builds the error result for a failed scan.
    ///
    /// Mirrors V1's `_error_result`: `ok` is false, the verdict is
    /// [`Verdict::Error`], the summary is `scan error: {message}`, and no
    /// findings are carried. `language` is whatever the caller was scanning as
    /// when the failure occurred.
    pub(crate) fn error(language: Language, elapsed_ms: u64, error: &CodeScanError) -> Self {
        Self {
            ok: false,
            verdict: Verdict::Error,
            summary: format!("scan error: {error}"),
            findings: Vec::new(),
            language,
            engine_version: ENGINE_VERSION,
            elapsed_ms,
        }
    }
}

/// Scans `code` written in `language` for security issues.
///
/// This is the sole public entry point of the capability. When `rules` is
/// `Some`, only rules whose id appears in it are run; `None` runs the language's
/// rules plus Bash rules for direct Python command literals. The action executor routes `"llm"` to the
/// injected local-model client; this direct regex entry point returns its
/// V1-compatible unavailable result for that mode. Only `"regex"` runs the
/// regex engine; any other value is an error result naming the supported modes.
///
/// Never returns `Err`: every failure is folded into an error [`ScanResult`],
/// because the caller must always be able to act on a verdict.
pub fn scan(code: &str, language: Language, rules: Option<&[String]>, mode: &str) -> ScanResult {
    let start = Instant::now();

    // V1 reports elapsed_ms = 0 for empty input, before the clock is consulted.
    if code.trim().is_empty() {
        return ScanResult::error(language, 0, &CodeScanError::InputEmpty);
    }

    if mode == LLM_MODE {
        return ScanResult::error(
            language,
            elapsed_ms(start),
            &CodeScanError::LlmUnavailable("LLM model not available".to_owned()),
        );
    }

    if mode != REGEX_MODE {
        return ScanResult::error(
            language,
            elapsed_ms(start),
            &CodeScanError::InvalidMode(mode.to_owned()),
        );
    }

    // Resolved before the pipeline runs so that a failure reports the language
    // actually scanned. V1 rebinds its `code`/`language` locals inside the try
    // block, so its error handler already sees the rewritten language.
    let targets = match resolve_targets(code, language) {
        Ok(targets) => targets,
        Err(error) => return ScanResult::error(language, elapsed_ms(start), &error),
    };
    let language = targets[0].1;
    let findings = scan_with_regex(&targets, rules);

    match findings {
        Ok(findings) => {
            let verdict = compute_verdict(&findings);
            let summary = build_summary(&findings, language);
            ScanResult {
                ok: true,
                verdict,
                summary,
                findings,
                language,
                engine_version: ENGINE_VERSION,
                elapsed_ms: elapsed_ms(start),
            }
        }
        Err(error) => ScanResult::error(language, elapsed_ms(start), &error),
    }
}

/// Keep the first payload as the reported language. The complete original
/// Bash command is always scanned last, including when a payload is Bash.
fn resolve_targets(
    code: &str,
    language: Language,
) -> Result<Vec<(Cow<'_, str>, Language)>, CodeScanError> {
    let mut targets = if language == Language::Bash {
        extract_inline_blocks(code)?
    } else {
        Vec::new()
    };
    targets.push((Cow::Borrowed(code), language));
    Ok(targets)
}

/// Keep snippets separate so matches cannot cross argument boundaries. Batch
/// by language to avoid recompiling the entire rule set for every snippet.
fn scan_with_regex(
    targets: &[(Cow<'_, str>, Language)],
    rules: Option<&[String]>,
) -> Result<Vec<Finding>, CodeScanError> {
    let mut python = Vec::new();
    let mut bash = Vec::new();
    for (position, (code, language)) in targets.iter().enumerate() {
        match language {
            Language::Bash => bash.push((position, code.as_ref())),
            Language::Python => {
                python.push((position, code.as_ref()));
                for command in extract_python_shell_commands(code) {
                    bash.push((position, command));
                }
            }
        }
    }
    let single_input = python.len() + bash.len() == 1;
    let mut hits = Vec::new();
    for (language, inputs) in [(Language::Python, python), (Language::Bash, bash)] {
        if inputs.is_empty() {
            continue;
        }
        let mut rule_set = load_rules(language)?;
        if let Some(enabled) = rules {
            rule_set.retain(|rule| enabled.contains(&rule.rule_id));
        }
        hits.extend(run_regex_rules_for_inputs(&inputs, &rule_set, language)?);
    }
    // Stable ordering retains the rule order within each payload.
    hits.sort_by_key(|(position, _)| *position);
    let findings = hits.into_iter().map(|(_, finding)| finding).collect();
    if single_input {
        return Ok(findings);
    }
    let mut merged = Vec::new();
    merge_findings(&mut merged, findings);
    Ok(merged)
}

/// Whole milliseconds elapsed since `start`, saturating rather than wrapping.
pub(crate) fn elapsed_ms(start: Instant) -> u64 {
    u64::try_from(start.elapsed().as_millis()).unwrap_or(u64::MAX)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn clean_code_passes_with_no_findings() {
        let result = scan("echo hello", Language::Bash, None, "regex");
        assert!(result.ok);
        assert_eq!(result.verdict, Verdict::Pass);
        assert!(result.findings.is_empty());
        assert_eq!(result.summary, "No issues found in bash code");
        assert_eq!(result.language, Language::Bash);
    }

    #[test]
    fn dangerous_code_reports_a_finding_and_warns() {
        let result = scan("rm -rf /tmp/test", Language::Bash, None, "regex");
        assert!(result.ok);
        assert_eq!(result.verdict, Verdict::Warn);
        assert!(!result.findings.is_empty());
    }

    #[test]
    fn empty_input_is_an_error_with_zero_elapsed() {
        for blank in ["", "   ", "\n\t "] {
            let result = scan(blank, Language::Python, None, "regex");
            assert!(!result.ok);
            assert_eq!(result.verdict, Verdict::Error);
            assert_eq!(result.summary, "scan error: empty input code");
            assert_eq!(result.elapsed_ms, 0);
            assert_eq!(result.language, Language::Python);
        }
    }

    #[test]
    fn inline_rewrite_resolves_the_language_before_the_pipeline_runs() {
        // V1 rebinds its code/language locals before entering the pipeline, so
        // an error result carries the rewritten language. Resolve once before
        // either the success or error path for the same contract in V2.
        let targets = resolve_targets(
            r#"python3 -c "import os; os.system('rm -rf /')""#,
            Language::Bash,
        )
        .unwrap();
        assert_eq!(targets[0].1, Language::Python);
        assert_eq!(targets[0].0, "import os; os.system('rm -rf /')");

        let targets = resolve_targets("echo hello", Language::Bash).unwrap();
        assert_eq!(targets[0].1, Language::Bash);
        assert!(matches!(targets[0].0, Cow::Borrowed(_)));

        let targets = resolve_targets("bash -c 'echo ok'", Language::Python).unwrap();
        assert_eq!(targets[0].1, Language::Python);
    }

    #[test]
    fn llm_mode_is_unavailable_in_this_build() {
        let result = scan("echo hello", Language::Bash, None, LLM_MODE);
        assert!(!result.ok);
        assert_eq!(result.verdict, Verdict::Error);
        assert_eq!(result.summary, "scan error: LLM model not available");
    }

    #[test]
    fn unknown_mode_is_an_error_result() {
        for mode in ["bogus", "", "Llm", "Regex", " llm "] {
            let result = scan("rm -rf /tmp/test", Language::Bash, None, mode);
            assert!(!result.ok, "{mode:?} must not run regex");
            assert_eq!(result.verdict, Verdict::Error, "{mode:?}");
            assert_eq!(
                result.summary,
                format!("scan error: invalid mode '{mode}'. Choose from: regex, llm"),
                "{mode:?}"
            );
            assert!(result.findings.is_empty(), "{mode:?}");
        }
    }

    #[test]
    fn inline_python_in_bash_reports_python() {
        // Extraction swaps code and language together before rules are loaded,
        // so a python snippet wrapped in bash is scanned and reported as python.
        let result = scan(
            r#"python3 -c "import os; os.system('rm -rf /')""#,
            Language::Bash,
            None,
            "regex",
        );
        assert_eq!(result.language, Language::Python);
    }

    #[test]
    fn rule_filter_narrows_the_active_set() {
        for (code, language) in [
            ("rm -rf /tmp/test", Language::Bash),
            (r#"os.system("rm -rf /tmp/test")"#, Language::Python),
            (
                r#"pickle.loads(data); os.system("rm -rf /tmp/test")"#,
                Language::Python,
            ),
        ] {
            let all = scan(code, language, None, "regex");
            assert!(!all.findings.is_empty());
            for finding in &all.findings {
                let narrowed = scan(
                    code,
                    language,
                    Some(std::slice::from_ref(&finding.rule_id)),
                    "regex",
                );
                assert_eq!(narrowed.verdict, Verdict::Warn);
                assert_eq!(narrowed.findings.as_slice(), std::slice::from_ref(finding));
            }

            let empty = scan(code, language, Some(&[]), "regex");
            assert!(empty.ok);
            assert_eq!(empty.verdict, Verdict::Pass);
            assert!(empty.findings.is_empty());
        }
    }

    #[test]
    fn inline_interpreters_preserve_outer_findings() {
        for dangerous in [
            "cat /etc/shadow",
            "rm -rf /tmp/test",
            "dd if=/dev/zero of=/dev/sda",
        ] {
            let control = scan(dangerous, Language::Bash, None, "regex");
            assert_eq!(control.verdict, Verdict::Warn);
            for interpreter in [r#"python3 -c "print(1)""#, r#"bash -c "echo hi""#] {
                for code in [
                    format!("{dangerous}; {interpreter}"),
                    format!("{interpreter} && {dangerous}"),
                ] {
                    let result = scan(&code, Language::Bash, None, "regex");
                    assert!(result.ok, "{code}: {}", result.summary);
                    assert_eq!(result.verdict, control.verdict, "{code}");
                    for expected in &control.findings {
                        assert!(
                            result
                                .findings
                                .iter()
                                .any(|finding| finding.rule_id == expected.rule_id),
                            "{code}: missing {}",
                            expected.rule_id
                        );
                    }
                }
            }
        }
    }

    #[test]
    fn inline_python_preserves_inner_and_outer_rule_filters() {
        let code = r#"cat /etc/shadow; python3 -c "pickle.loads(data)""#;
        let python = scan("pickle.loads(data)", Language::Python, None, "regex");
        let bash = scan("cat /etc/shadow", Language::Bash, None, "regex");
        assert!(!python.findings.is_empty());
        assert!(!bash.findings.is_empty());
        let combined = scan(code, Language::Bash, None, "regex");
        assert!(combined.ok);
        assert_eq!(combined.language, Language::Python);
        for expected in python.findings.iter().chain(&bash.findings) {
            let filtered = scan(
                code,
                Language::Bash,
                Some(std::slice::from_ref(&expected.rule_id)),
                "regex",
            );
            assert_eq!(filtered.verdict, Verdict::Warn);
            assert_eq!(filtered.findings, vec![expected.clone()]);
            assert!(combined.findings.contains(expected));
        }
        let empty = scan(code, Language::Bash, Some(&[]), "regex");
        assert!(empty.ok);
        assert_eq!(empty.verdict, Verdict::Pass);
        assert!(empty.findings.is_empty());
    }

    #[test]
    fn overlapping_shell_findings_are_merged_without_duplicate_evidence() {
        for code in [
            r#"python3 -c "subprocess.Popen('wipefs -a /dev/sda')""#,
            r#"bash -c "wipefs -a /dev/sda""#,
            r#"wipefs -a /dev/sda; python3 -c "subprocess.Popen('wipefs -a /dev/sda'); subprocess.run('shred /dev/sdb')""#,
        ] {
            let result = scan(
                code,
                Language::Bash,
                Some(&["shell-disk-wipe".to_owned()]),
                "regex",
            );
            let expected = scan(
                if code.contains("shred") {
                    "wipefs -a /dev/sda; shred /dev/sdb"
                } else {
                    "wipefs -a /dev/sda"
                },
                Language::Bash,
                Some(&["shell-disk-wipe".to_owned()]),
                "regex",
            );
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, expected.verdict, "{code}");
            assert_eq!(result.findings, expected.findings, "{code}");
        }
    }

    #[test]
    fn inline_findings_follow_the_first_matching_block_across_languages() {
        let rules = [
            "shell-persistence".to_owned(),
            "py-unsafe-deserialization".to_owned(),
        ];
        let bash = "sh -c 'systemctl enable fixture.service'";
        let python = "python -c 'pickle.loads(sample)'";
        for (command, first, second) in [
            (format!("{bash};{python};{bash}"), &rules[0], &rules[1]),
            (format!("{python};{bash};{python}"), &rules[1], &rules[0]),
        ] {
            let result = scan(&command, Language::Bash, Some(&rules), "regex");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .map(|f| &f.rule_id)
                    .collect::<Vec<_>>(),
                [first, second]
            );
        }
    }

    #[test]
    fn inline_later_payload_is_scanned_with_its_own_rules() {
        let rules = ["py-unsafe-deserialization".to_owned()];
        let expected = scan(
            "pickle.loads(sample)",
            Language::Python,
            Some(&rules),
            "regex",
        );
        assert_eq!(expected.verdict, Verdict::Warn);
        for code in [
            r#"python3 -c "print(1)" && python3 -c "pickle.loads(sample)""#,
            r"sh -c 'echo ok' | python -c 'pickle.loads(sample)'",
            r"python -c 'pickle.loads(sample)';python -c 'pickle.loads(sample)'",
        ] {
            let result = scan(code, Language::Bash, Some(&rules), "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.findings, expected.findings, "{code}");
            assert_eq!(
                scan(code, Language::Bash, Some(&[]), "regex").verdict,
                Verdict::Pass
            );
        }
    }

    #[test]
    fn inline_interpreter_can_follow_a_separator_without_space() {
        for separator in [";", "&&", "||", "|", "&", "\n"] {
            let code = format!("echo ok{separator}python3 -c 'pickle.loads(sample)'");
            let result = scan(&code, Language::Bash, None, "regex");
            assert_eq!(result.language, Language::Python, "{code}");
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
        }
    }

    #[test]
    fn inline_substitutions_are_commands_inside_double_quotes() {
        for code in [
            r#"echo "$(python3 -c 'pickle.loads(sample)')""#,
            r#"echo "`python3 -c 'pickle.loads(sample)'`""#,
            r#"echo "$(echo "$(python3 -c 'pickle.loads(sample)')")""#,
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert_eq!(result.language, Language::Python, "{code}");
        }
    }

    #[test]
    fn inline_literal_text_and_comments_are_not_commands() {
        for code in [
            r#"echo "example python3 -c 'pickle.loads(sample)'""#,
            r#"echo 'example python3 -c "pickle.loads(sample)"'"#,
            r#"echo "\$(python3 -c 'pickle.loads(sample)')""#,
            "echo \"$(echo ok # python -c 'pickle.loads(sample)'\n)\"",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert_eq!(result.language, Language::Bash, "{code}");
            assert_eq!(result.verdict, Verdict::Pass, "{code}");
        }
    }

    #[test]
    fn harmless_inline_interpreters_still_pass() {
        for code in [
            r#"python3 -c "print(1)""#,
            r#"echo hello; python3 -c "print(1)""#,
            r#"bash -c "echo hi" && echo done"#,
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Pass, "{code}");
            assert!(result.findings.is_empty(), "{code}");
        }
    }

    #[test]
    fn large_multiline_input_scans_the_tail_without_resource_exhaustion() {
        let filler = (0..4_000)
            .map(|index| format!("echo line-{index}"))
            .collect::<Vec<_>>()
            .join("\n");
        let result = scan(
            &format!("{filler}\nrm -rf /tmp/test"),
            Language::Bash,
            None,
            "regex",
        );
        assert!(result.ok, "{}", result.summary);
        assert!(
            result
                .findings
                .iter()
                .any(|finding| finding.rule_id == "shell-recursive-delete"),
            "tail rule was not reported: {:?}",
            result.findings
        );
    }

    #[test]
    fn long_python_literals_do_not_exhaust_command_extraction() {
        for quote in ["\"", "'", "\"\"\"", "'''"] {
            let code = format!("example = {quote}{}{quote}", "a".repeat(600_000));
            let result = scan(&code, Language::Python, None, "regex");
            assert!(result.ok, "{}", result.summary);
            assert_eq!(result.verdict, Verdict::Pass);
            assert!(result.findings.is_empty());
        }
    }

    #[test]
    fn result_serializes_in_v1_field_order_without_escaping_utf8() {
        // The whole JSON contract in one place: top-level key order, finding
        // key order, two-space indent, and raw UTF-8 for desc_zh.
        let result = scan("rm -rf /tmp/test", Language::Bash, None, "regex");
        let json = serde_json::to_string_pretty(&result).expect("result serializes");

        let top_keys: Vec<&str> = [
            "\"ok\"",
            "\"verdict\"",
            "\"summary\"",
            "\"findings\"",
            "\"language\"",
            "\"engine_version\"",
            "\"elapsed_ms\"",
        ]
        .into_iter()
        .filter(|key| json.contains(key))
        .collect();
        assert_eq!(top_keys.len(), 7, "a top-level key is missing: {json}");
        // Order check: each key appears after the previous one.
        let mut cursor = 0;
        for key in [
            "\"ok\"",
            "\"verdict\"",
            "\"summary\"",
            "\"findings\"",
            "\"language\"",
            "\"engine_version\"",
            "\"elapsed_ms\"",
        ] {
            let at = json.find(key).expect("key present");
            assert!(at >= cursor, "key {key} is out of order");
            cursor = at;
        }

        // desc_zh stays raw UTF-8 rather than \uXXXX escapes.
        assert!(!json.contains("\\u"), "non-ASCII was escaped: {json}");
        assert!(json.contains("递归删除"), "expected raw Chinese in {json}");

        // Two-space indent, first key on its own line.
        assert!(
            json.starts_with("{\n  \"ok\":"),
            "unexpected layout: {json}"
        );
    }

    #[test]
    fn large_python_input_keeps_deserialization_finding() {
        // Regression for #11853: appending benign padding pushed a Python scan
        // past a ~104 KiB extractor backtracking cliff, which failed the whole
        // scan (`verdict=error`, `findings=[]`). The head hit must survive at the
        // reported byte sizes, which straddle the failure point and both budget
        // tiers.
        let filler = "value = evaluate(expression)\nprint(result)\ntotal = sum(items)\n";
        let hit = "pickle.loads(blob)\n";
        for reps in [1674usize, 1675, 3000, 10000] {
            let code = format!("{hit}{}", filler.repeat(reps));
            let result = scan(&code, Language::Python, None, "regex");
            assert!(
                result.ok,
                "reps={reps} len={} summary={}",
                code.len(),
                result.summary
            );
            assert_eq!(
                result.verdict,
                Verdict::Warn,
                "reps={reps} len={}",
                code.len()
            );
            assert!(
                result
                    .findings
                    .iter()
                    .any(|finding| finding.rule_id == "py-unsafe-deserialization"),
                "reps={reps} len={} findings={:?}",
                code.len(),
                result
                    .findings
                    .iter()
                    .map(|finding| &finding.rule_id)
                    .collect::<Vec<_>>()
            );
        }
    }

    #[test]
    fn reordered_python_subprocess_keyword_arguments_match_first_position() {
        for (first_pos, reordered, expected_rule) in [
            (
                "import subprocess\nsubprocess.run(args=\"rm -rf /\", shell=True)",
                "import subprocess\nsubprocess.run(shell=True, args=\"rm -rf /\")",
                "shell-recursive-delete",
            ),
            (
                "import subprocess\nsubprocess.Popen(args=\"cat /etc/shadow\", shell=True)",
                "import subprocess\nsubprocess.Popen(shell=True, args=\"cat /etc/shadow\")",
                "shell-read-sensitive-file",
            ),
            (
                r#"subprocess.call(args="rm -rf /", cwd="/tmp", shell=True)"#,
                r#"subprocess.call(cwd="/tmp", shell=True, args="rm -rf /")"#,
                "shell-recursive-delete",
            ),
            (
                r#"subprocess.check_call(args="rm -rf /", env={"A": "1"}, shell=True)"#,
                r#"subprocess.check_call(env={"A": "1"}, shell=True, args="rm -rf /")"#,
                "shell-recursive-delete",
            ),
            (
                r#"subprocess.check_output(args="cat /etc/shadow", shell=True)"#,
                r#"subprocess.check_output(shell=True, args="cat /etc/shadow")"#,
                "shell-read-sensitive-file",
            ),
            (
                r#"os.popen(cmd="cat /etc/shadow", mode="r")"#,
                r#"os.popen(mode="r", cmd="cat /etc/shadow")"#,
                "shell-read-sensitive-file",
            ),
            (
                r#"subprocess.getoutput(cmd="rm -rf /", encoding="utf-8")"#,
                r#"subprocess.getoutput(encoding="utf-8", cmd="rm -rf /")"#,
                "shell-recursive-delete",
            ),
            (
                r#"subprocess.getstatusoutput(cmd="rm -rf /", encoding="utf-8")"#,
                r#"subprocess.getstatusoutput(encoding="utf-8", cmd="rm -rf /")"#,
                "shell-recursive-delete",
            ),
        ] {
            let baseline = scan(first_pos, Language::Python, None, "regex");
            let actual = scan(reordered, Language::Python, None, "regex");
            assert!(actual.ok, "{reordered}: {}", actual.summary);
            assert_eq!(actual.language, Language::Python, "{reordered}");
            assert_eq!(actual.verdict, Verdict::Warn, "{reordered}");
            assert_eq!(actual.verdict, baseline.verdict, "{reordered}");
            assert_eq!(actual.findings, baseline.findings, "{reordered}");
            assert_eq!(actual.summary, baseline.summary, "{reordered}");
            assert!(
                actual
                    .findings
                    .iter()
                    .any(|finding| finding.rule_id == expected_rule),
                "{reordered}: missing {expected_rule} in {:?}",
                actual.findings
            );
        }

        let inline = scan(
            r#"python3 -c 'import subprocess; subprocess.run(shell=True, args="rm -rf /")'"#,
            Language::Bash,
            None,
            "regex",
        );
        assert!(inline.ok, "{}", inline.summary);
        assert_eq!(inline.language, Language::Python);
        assert_eq!(inline.verdict, Verdict::Warn);
        assert!(
            inline
                .findings
                .iter()
                .any(|finding| finding.rule_id == "shell-recursive-delete")
        );

        let non_matching = scan(
            r#"subprocess.run(shell=True, my_args="rm -rf /")"#,
            Language::Python,
            None,
            "regex",
        );
        assert!(non_matching.ok);
        assert_eq!(non_matching.verdict, Verdict::Pass);
        assert_eq!(non_matching.findings, []);
    }
}
