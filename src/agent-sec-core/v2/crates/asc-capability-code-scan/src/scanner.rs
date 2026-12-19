//! Scan orchestration: the single entry point that turns code into a verdict.
//!
//! It validates input, scans Bash input alongside an extracted interpreter payload,
//! optionally narrows the rule set, runs the regex engine, and assembles a
//! [`ScanResult`]. Every failure is turned into an error result rather than
//! propagated, because the caller must always receive a verdict.

use std::time::Instant;

use crate::engine::run_regex_rules_for_inputs;
use crate::errors::CodeScanError;
use crate::extractor::{InlineExtraction, extract_inline_report, extract_python_shell_commands};
use crate::findings::{Finding, Verdict, build_summary, compute_verdict, merge_findings};
use crate::rules::{Language, load_rules};
use crate::run_regex_rules;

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
/// engine_version, elapsed_ms, extraction_incomplete`. `serde_json` preserves
/// struct field order and leaves non-ASCII unescaped, so `desc_zh` stays raw
/// UTF-8 as the goldens require.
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
    /// Some inline command tail could not be parsed; completed payloads still
    /// contributed their findings.
    pub extraction_incomplete: bool,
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
            extraction_incomplete: false,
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
    // actually scanned. Every supported inline payload of a Bash command is
    // scanned in addition to the complete command, so no wrapper can hide an
    // outer finding and an earlier call cannot suppress a later one.
    let payloads = if language == Language::Bash {
        extract_inline_report(code)
    } else {
        InlineExtraction {
            payloads: Vec::new(),
            incomplete: false,
        }
    };
    let scanned_language = payloads
        .payloads
        .first()
        .map_or(language, |(_, item)| *item);
    let extraction_incomplete = payloads.incomplete;
    let findings = scan_payloads(code, language, &payloads.payloads, rules);

    match findings {
        Ok(findings) => {
            let verdict = compute_verdict(&findings);
            let summary = build_summary(&findings, scanned_language);
            ScanResult {
                ok: true,
                verdict,
                summary,
                findings,
                language: scanned_language,
                engine_version: ENGINE_VERSION,
                elapsed_ms: elapsed_ms(start),
                extraction_incomplete,
            }
        }
        Err(error) => ScanResult::error(scanned_language, elapsed_ms(start), &error),
    }
}

/// Scans the complete Bash command plus every extracted inline payload.
///
/// Payload findings come first, in source order, then the findings of the
/// complete command are merged in; overlapping rule ids combine their evidence.
fn scan_payloads(
    code: &str,
    language: Language,
    payloads: &[(String, Language)],
    rules: Option<&[String]>,
) -> Result<Vec<Finding>, CodeScanError> {
    if payloads.is_empty() {
        return scan_with_regex(code, language, rules);
    }
    let mut findings = Vec::new();
    for (payload_code, payload_language) in payloads {
        merge_findings(
            &mut findings,
            scan_with_regex(payload_code, *payload_language, rules)?,
        );
    }
    merge_findings(&mut findings, scan_with_regex(code, Language::Bash, rules)?);
    Ok(findings)
}

/// Loads the rule set for `language`, narrows it, and runs the regex engine.
///
/// # Errors
/// Propagates the first rule- or engine-layer failure so [`scan`] can render it
/// as an error result.
fn scan_with_regex(
    code: &str,
    language: Language,
    rules: Option<&[String]>,
) -> Result<Vec<Finding>, CodeScanError> {
    let mut rule_set = load_rules(language)?;
    if let Some(enabled) = rules {
        rule_set.retain(|rule| enabled.iter().any(|id| id == &rule.rule_id));
    }
    let mut findings = run_regex_rules(code, &rule_set, language)?;
    if language == Language::Python {
        let commands = extract_python_shell_commands(code);
        if !commands.is_empty() {
            let mut shell_rules = load_rules(Language::Bash)?;
            if let Some(enabled) = rules {
                shell_rules.retain(|rule| enabled.iter().any(|id| id == &rule.rule_id));
            }
            merge_findings(
                &mut findings,
                run_regex_rules_for_inputs(&commands, &shell_rules, Language::Bash)?,
            );
        }
    }
    Ok(findings)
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
        // Scan reports the rewritten language even though the full command is
        // also scanned as Bash, so an error result carries the same language.
        assert_eq!(
            extract_inline_report(r#"python3 -c "import os; os.system('rm -rf /')""#).payloads,
            vec![(
                "import os; os.system('rm -rf /')".to_owned(),
                Language::Python
            )]
        );
        assert!(
            extract_inline_report("rm -rf /tmp/test")
                .payloads
                .is_empty()
        );
        // Extraction only runs for Bash input; the Python-language path has no
        // payloads to scan in addition to the source.
        assert_eq!(
            scan("bash -c 'rm -rf /'", Language::Python, None, "regex").language,
            Language::Python
        );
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
    fn path_operand_keeps_the_outer_bash_finding() {
        // `rm -- /tmp/python3` is not an interpreter call; the recursive delete
        // must survive and no Python payload may be reported from the operand.
        let result = scan(
            r#"rm -rf -- /tmp/python3 -c "print(1)""#,
            Language::Bash,
            None,
            "regex",
        );
        assert!(result.ok, "{}", result.summary);
        assert_eq!(result.verdict, Verdict::Warn);
        let rule_ids: Vec<&str> = result
            .findings
            .iter()
            .map(|finding| finding.rule_id.as_str())
            .collect();
        assert_eq!(rule_ids, vec!["shell-recursive-delete"]);
    }

    #[test]
    fn earlier_path_payload_does_not_hide_a_later_python_payload() {
        for code in [
            r#"/bin/bash -c "echo hi"; python3 -c "pickle.loads(data)""#,
            r#"/bin/bash -c "echo hi"; /usr/bin/python3 -c "pickle.loads(data)""#,
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert!(
                result
                    .findings
                    .iter()
                    .any(|finding| finding.rule_id == "py-unsafe-deserialization"),
                "{code}: {:?}",
                result.findings
            );
        }
    }

    #[test]
    fn valid_command_positions_keep_the_python_finding() {
        // Control-flow bodies, branches and wrapper option values are
        // executable positions; the Python finding and verdict must survive.
        for code in [
            r#"if true; then /usr/bin/python3 -c "pickle.loads(data)"; fi"#,
            r#"sudo -u root /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"if false; then :; else /usr/bin/python3 -c "pickle.loads(data)"; fi"#,
            r#"true && /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"false || /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"case x in a) /usr/bin/python3 -c "pickle.loads(data)" ;; esac"#,
            r#"env -u FOO /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"command /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo -k /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo -K /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo --reset-timestamp /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo --remove-timestamp /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo --no-update /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo FOO=bar /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo -- FOO=bar /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"env -- FOO=bar /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"/usr/bin/python3 -c "pickle.loads(data)" # don't run"#,
            "echo hi # comment\n/usr/bin/python3 -c 'pickle.loads(data)'",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(
                result
                    .findings
                    .iter()
                    .any(|finding| finding.rule_id == "py-unsafe-deserialization"),
                "{code}: {:?}",
                result.findings
            );
        }
    }

    #[test]
    fn query_modes_do_not_reach_rule_packs() {
        // A query wrapper prints its operands; it never executes them, so the
        // inner Python text must not be scanned as Python.
        for code in [
            r#"sudo -l /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo -l python3 -c "pickle.loads(data)""#,
            r#"sudo --help python3 -c "pickle.loads(data)""#,
            r#"sudo -v /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"sudo --validate /usr/bin/python3 -c "pickle.loads(data)""#,
            r#"command -v python3 -c "pickle.loads(data)""#,
            "sudo -k",
            "sudo -K",
        ] {
            let result = scan(
                code,
                Language::Bash,
                Some(&["py-unsafe-deserialization".to_owned()]),
                "regex",
            );
            assert!(result.ok, "{code}: {}", result.summary);
            assert!(result.findings.is_empty(), "{code}: {:?}", result.findings);
        }
    }

    #[test]
    fn incomplete_extraction_is_surfaced_with_completed_findings() {
        let complete = scan(
            r#"/usr/bin/python3 -c "pickle.loads(data)""#,
            Language::Bash,
            None,
            "regex",
        );
        assert!(!complete.extraction_incomplete);
        let result = scan(
            r#"/usr/bin/python3 -c "pickle.loads(data)"; /usr/bin/python3 -c "pickle.loads(data)"#,
            Language::Bash,
            None,
            "regex",
        );
        assert!(result.ok, "{}", result.summary);
        assert_eq!(result.verdict, Verdict::Warn);
        assert!(result.extraction_incomplete);
        assert_eq!(
            result
                .findings
                .iter()
                .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                .count(),
            1
        );
        assert!(!scan("pickle.loads(data)", Language::Python, None, "regex").extraction_incomplete);
    }

    #[test]
    fn parameter_expansion_keeps_the_following_python_finding() {
        for code in [
            "echo ${#HOME}; /usr/bin/python3 -c 'pickle.loads(data)'",
            "echo ${#HOME}; python3 -c 'pickle.loads(data)'",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn comment_quote_does_not_swallow_the_following_python_finding() {
        for code in [
            "# python3 -c '\npython3 -c 'pickle.loads(data)'",
            "# /usr/bin/python3 -c '\n/usr/bin/python3 -c 'pickle.loads(data)'",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn quoted_expansion_keeps_the_following_python_finding() {
        for code in [
            r#"echo ${VAR:-"{"}; /usr/bin/python3 -c 'pickle.loads(data)'"#,
            r#"echo ${VAR:-"{"}; python3 -c 'pickle.loads(data)'"#,
            r#"echo ${VAR:-"}"}; /usr/bin/python3 -c 'pickle.loads(data)'"#,
            r#"echo ${VAR:-"}"}; python3 -c 'pickle.loads(data)'"#,
            "echo ${V:-'} # note'}; python3 -c 'pickle.loads(data)'",
            "echo ${V:-'} # note'}; /usr/bin/python3 -c 'pickle.loads(data)'",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn expansion_command_substitution_keeps_the_python_finding() {
        for code in [
            "unset V; echo ${V:-$(/usr/bin/python3 -c 'pickle.loads(data)')}",
            "unset V; echo ${V:=$(/usr/bin/python3 -c 'pickle.loads(data)')}",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn substitution_comment_quote_keeps_the_python_finding() {
        for code in [
            "unset V; echo ${V:-$(echo hi # don't\n)}; /usr/bin/python3 -c 'pickle.loads(data)'",
            "unset V; echo ${V:-$(echo hi # don't\n)}; python3 -c 'pickle.loads(data)'",
            "unset V; echo ${V:-$(echo hi # \"quote\n)}; /usr/bin/python3 -c 'pickle.loads(data)'",
            "unset V; echo ${V:=$(echo hi # \"quote\n)}; python3 -c 'pickle.loads(data)'",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code:?}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code:?}");
            assert!(!result.extraction_incomplete, "{code:?}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code:?}"
            );
        }
    }

    #[test]
    fn literal_expansion_parenthesis_has_no_invocation() {
        // Rule-matching payloads inside literal parentheses must still be
        // ignored: extraction, not the rule pack, is what rejects them.
        for code in [
            r"echo ${V:-(/usr/bin/python3 -c 'pickle.loads(data)')}",
            r#"echo ${V:-(python3 -c "pickle.loads(data)")}"#,
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert!(!result.extraction_incomplete, "{code}");
            assert!(
                result
                    .findings
                    .iter()
                    .all(|finding| finding.rule_id != "py-unsafe-deserialization"),
                "{code}: {:?}",
                result.findings
            );
        }
    }

    #[test]
    fn nested_substitution_and_subshell_keep_the_python_finding() {
        for code in [
            "unset V; echo ${V:-$(echo $(/usr/bin/python3 -c 'pickle.loads(data)'))}",
            "unset V; echo ${V:-$( (/usr/bin/python3 -c 'pickle.loads(data)') )}",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn operator_adjacent_and_arithmetic_groups_keep_the_python_finding() {
        for code in [
            "unset V; echo ${V:-$(if(true); then /usr/bin/python3 -c 'pickle.loads(data)'; fi)}",
            "unset V; echo ${V:-$(echo $((1+(2))); /usr/bin/python3 -c 'pickle.loads(data)')}",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn expansion_hash_inside_substitution_keeps_the_python_finding() {
        for code in [
            "unset V W; echo ${V:-$(echo ${W:- # marker})}; /usr/bin/python3 -c 'pickle.loads(data)'",
            "unset V W; echo ${V:-$(echo ${W:- # marker})}; python3 -c 'pickle.loads(data)'",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn plain_path_interpreter_literal_characters_keep_the_python_finding() {
        for code in [
            "/opt/venv@3/bin/python3 -c 'pickle.loads(data)'",
            "/home/用户/python3 -c 'pickle.loads(data)'",
        ] {
            let result = scan(code, Language::Bash, None, "regex");
            assert!(result.ok, "{code}: {}", result.summary);
            assert_eq!(result.verdict, Verdict::Warn, "{code}");
            assert!(!result.extraction_incomplete, "{code}");
            assert_eq!(
                result
                    .findings
                    .iter()
                    .filter(|finding| finding.rule_id == "py-unsafe-deserialization")
                    .count(),
                1,
                "{code}"
            );
        }
    }

    #[test]
    fn decoded_payload_reaches_the_rule_pack_for_both_forms() {
        for code in [
            r#"python3 -c "import shutil; shutil.rmtree(\"x\")""#,
            r#"/usr/bin/python3 -c "import shutil; shutil.rmtree(\"x\")""#,
        ] {
            let result = scan(
                code,
                Language::Bash,
                Some(&["py-recursive-delete".to_owned()]),
                "regex",
            );
            assert!(result.ok, "{code}: {}", result.summary);
            assert!(
                result
                    .findings
                    .iter()
                    .any(|finding| finding.rule_id == "py-recursive-delete"),
                "{code}: {:?}",
                result.findings
            );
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
