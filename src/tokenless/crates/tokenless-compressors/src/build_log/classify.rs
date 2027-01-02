//! Dialect evidence and semantic line roles for build/test logs.

use std::collections::HashSet;

use super::BuildLogMode;
use super::template::generic_progress_template;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum BuildLogFormat {
    Cargo,
    Pytest,
    Unittest,
    Npm,
    Jest,
    Go,
    Make,
    Generic,
}

#[derive(Debug, Clone, Copy, Default, PartialEq, Eq)]
pub(crate) struct Evidence {
    pub(crate) strong: usize,
    pub(crate) weak: usize,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum LineRole {
    Diagnostic,
    Summary,
    Phase,
    Routine(RoutineFamily),
    Unknown,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub(crate) enum RoutineFamily {
    CargoCompile,
    CargoDownload,
    CargoTestPass,
    PytestPass,
    PytestProgress,
    UnittestPass,
    NpmFetch,
    NpmSpinner,
    PnpmProgress,
    JestPass,
    VitestPass,
    GoDownload,
    GoPass,
    MakeCompile,
    Generic,
}

impl RoutineFamily {
    pub(crate) fn label(self) -> &'static str {
        match self {
            Self::CargoCompile => "compilation progress",
            Self::CargoDownload => "dependency download",
            Self::CargoTestPass => "passing test",
            Self::PytestPass => "passing test",
            Self::PytestProgress => "test progress",
            Self::UnittestPass => "passing test",
            Self::NpmFetch => "package fetch",
            Self::NpmSpinner => "spinner progress",
            Self::PnpmProgress => "package progress",
            Self::JestPass => "passing test suite",
            Self::VitestPass => "passing test",
            Self::GoDownload => "dependency download",
            Self::GoPass => "passing package",
            Self::MakeCompile => "compiler invocation",
            Self::Generic => "repeated progress",
        }
    }
}

pub(crate) fn format_evidence(format: BuildLogFormat, line: &str) -> Evidence {
    let trimmed = line.trim();
    let lower = trimmed.to_ascii_lowercase();
    let (strong, weak) = match format {
        BuildLogFormat::Cargo => (
            trimmed.starts_with("error[E")
                || trimmed.starts_with("test result:")
                || (trimmed.starts_with("Finished ") && trimmed.contains(" profile [")),
            !super::maven::is_download_line(trimmed)
                && starts_any(
                    trimmed,
                    &[
                        "$ cargo ",
                        "Compiling ",
                        "Checking ",
                        "Downloading ",
                        "Downloaded ",
                        "Updating crates.io index",
                    ],
                ),
        ),
        BuildLogFormat::Pytest => (
            trimmed.contains("test session starts")
                || trimmed.trim_matches('=').trim() == "FAILURES"
                || trimmed.contains("short test summary info")
                || is_pytest_summary(trimmed, &lower),
            pytest_outcome(trimmed).is_some(),
        ),
        BuildLogFormat::Unittest => (
            is_unittest_run_summary(trimmed),
            unittest_outcome(trimmed).is_some(),
        ),
        BuildLogFormat::Npm => (
            trimmed.starts_with("npm ERR!") || trimmed.starts_with("npm error"),
            trimmed.starts_with("$ npm ")
                || trimmed.starts_with("npm http fetch ")
                || trimmed.starts_with("npm warn "),
        ),
        BuildLogFormat::Jest => (
            starts_any(trimmed, &["Test Suites:", "Snapshots:"])
                || (trimmed.starts_with("Tests:")
                    && (lower.contains("passed") || lower.contains("failed"))),
            !super::vitest::is_vitest_spec_line(trimmed)
                && (starts_any(trimmed, &["PASS ", "FAIL ", "RUNS "])
                    || trimmed.starts_with('✓')
                    || trimmed.starts_with('✕')),
        ),
        BuildLogFormat::Go => (
            starts_any(trimmed, &["=== RUN", "--- PASS:", "--- FAIL:"])
                || trimmed.starts_with("FAIL\t")
                || is_go_diagnostic(trimmed),
            trimmed.starts_with("$ go ")
                || trimmed.starts_with("go: downloading ")
                || trimmed.starts_with("ok  \t"),
        ),
        BuildLogFormat::Make => (
            trimmed.starts_with("make: ***")
                || (trimmed.starts_with("make")
                    && (trimmed.contains("Entering directory")
                        || trimmed.contains("Leaving directory")))
                || is_c_diagnostic(trimmed),
            is_compiler_command(trimmed),
        ),
        BuildLogFormat::Generic => (false, false),
    };
    Evidence {
        strong: usize::from(strong),
        weak: usize::from(weak),
    }
}

pub(crate) fn classify(
    line: &str,
    format: BuildLogFormat,
    generic_templates: &HashSet<String>,
    mode: BuildLogMode,
) -> LineRole {
    let trimmed = line.trim();
    let lower = trimmed.to_ascii_lowercase();
    if is_diagnostic(trimmed, &lower, format)
        || (mode == BuildLogMode::DiagnosticFailure && is_failure_mode_anchor(trimmed))
    {
        return LineRole::Diagnostic;
    }
    if is_summary(trimmed, &lower, format) {
        return LineRole::Summary;
    }
    if is_phase(trimmed, format) {
        return LineRole::Phase;
    }
    if let Some(family) = routine_family(trimmed, format, generic_templates)
        && !(mode == BuildLogMode::DiagnosticFailure && family == RoutineFamily::Generic)
    {
        return LineRole::Routine(family);
    }
    LineRole::Unknown
}

pub(crate) fn is_failure_mode_anchor(trimmed: &str) -> bool {
    trimmed.starts_with('^')
        || trimmed.starts_with('~')
        || trimmed.starts_with('|')
        || trimmed.starts_with("-->")
        || trimmed.starts_with("= note:")
        || trimmed.starts_with("= help:")
        || trimmed.starts_with("E   ")
        || trimmed.starts_with(">   ")
        || (trimmed.starts_with("--- ") && !trimmed.starts_with("--- PASS:"))
        || trimmed.starts_with("+++ ")
        || trimmed.starts_with('●')
        || trimmed.contains("panicked at ")
        || trimmed.contains("AssertionError")
        || trimmed.starts_with("Expected:")
        || trimmed.starts_with("Received:")
        || trimmed.starts_with("Actual:")
        || trimmed.starts_with("left:")
        || trimmed.starts_with("right:")
        || trimmed.starts_with("BUILD FAILED")
        || trimmed.starts_with("BUILD FAILURE")
        || trimmed.starts_with("FAILED:")
        || trimmed.starts_with("ninja: build stopped:")
        || trimmed.starts_with("make: ***")
        || (trimmed.starts_with("===") && trimmed.contains("short test summary info"))
}

fn is_diagnostic(trimmed: &str, lower: &str, format: BuildLogFormat) -> bool {
    let generic = [
        "error",
        "warning",
        "warn",
        "failed",
        "failure",
        "fatal",
        "panic",
        "exception",
        "assertion",
        "assert",
    ]
    .iter()
    .any(|signal| contains_signal_word(lower, signal))
        || [
            "segmentation fault",
            "core dumped",
            "out of memory",
            "permission denied",
            "command not found",
            "timed out",
        ]
        .iter()
        .any(|signal| lower.contains(signal));
    generic
        || trimmed.starts_with('✕')
        || trimmed.starts_with('✗')
        || matches!(format, BuildLogFormat::Pytest)
            && (starts_any(trimmed, &["FAILED ", "ERROR ", "XPASS ", "XFAIL "])
                || [" FAILED", " ERROR", " XPASS", " XFAIL"]
                    .iter()
                    .any(|marker| trimmed.contains(marker)))
        || is_go_diagnostic(trimmed)
        || is_c_diagnostic(trimmed)
        || matches!(format, BuildLogFormat::Npm) && trimmed.starts_with("npm ERR!")
        || matches!(format, BuildLogFormat::Go) && trimmed.starts_with("--- FAIL:")
        || matches!(format, BuildLogFormat::Jest) && trimmed.starts_with("FAIL ")
        || matches!(format, BuildLogFormat::Unittest)
            && unittest_outcome(trimmed).is_some_and(|outcome| outcome != "ok")
}

fn contains_signal_word(value: &str, signal: &str) -> bool {
    value.match_indices(signal).any(|(start, matched)| {
        let end = start + matched.len();
        let before = value[..start].chars().next_back();
        let after = value[end..].chars().next();
        before.is_none_or(|character| !is_identifier_character(character))
            && after.is_none_or(|character| !is_identifier_character(character))
    })
}

fn is_identifier_character(character: char) -> bool {
    character.is_ascii_alphanumeric() || matches!(character, '_' | '-')
}

fn is_summary(trimmed: &str, lower: &str, format: BuildLogFormat) -> bool {
    lower.starts_with("exit code:")
        || lower.starts_with("exit status:")
        || trimmed.starts_with("test result:")
        || matches!(format, BuildLogFormat::Cargo) && trimmed.starts_with("Finished ")
        || matches!(format, BuildLogFormat::Pytest) && is_pytest_summary(trimmed, lower)
        || matches!(format, BuildLogFormat::Unittest)
            && (is_unittest_run_summary(trimmed)
                || trimmed == "OK"
                || starts_any(trimmed, &["OK (", "FAILED ("]))
        || matches!(format, BuildLogFormat::Npm)
            && (lower.starts_with("added ")
                || lower.starts_with("removed ")
                || lower.starts_with("changed ")
                || lower.starts_with("found ")
                || lower.contains("packages are looking for funding"))
        || matches!(format, BuildLogFormat::Jest)
            && starts_any(trimmed, &["Test Suites:", "Tests:", "Snapshots:", "Time:"])
        || matches!(format, BuildLogFormat::Go)
            && (trimmed.starts_with("PASS") || trimmed.starts_with("FAIL\t"))
}

fn is_phase(trimmed: &str, format: BuildLogFormat) -> bool {
    trimmed.starts_with("$ ")
        || trimmed.contains("test session starts")
        || trimmed.contains("short test summary info")
        || trimmed.trim_matches('=').trim() == "FAILURES"
        || trimmed.starts_with("collected ")
        || matches!(format, BuildLogFormat::Cargo) && trimmed.starts_with("running ")
        || matches!(format, BuildLogFormat::Make)
            && (trimmed.contains("Entering directory") || trimmed.contains("Leaving directory"))
        || matches!(format, BuildLogFormat::Npm) && trimmed.starts_with("> ")
}

fn routine_family(
    trimmed: &str,
    format: BuildLogFormat,
    generic_templates: &HashSet<String>,
) -> Option<RoutineFamily> {
    match format {
        BuildLogFormat::Cargo => {
            if starts_any(trimmed, &["Compiling ", "Checking ", "Building ", "Fresh "]) {
                Some(RoutineFamily::CargoCompile)
            } else if !super::maven::is_download_line(trimmed)
                && starts_any(trimmed, &["Downloading ", "Downloaded "])
            {
                Some(RoutineFamily::CargoDownload)
            } else if trimmed.starts_with("test ") && trimmed.ends_with(" ... ok") {
                Some(RoutineFamily::CargoTestPass)
            } else {
                None
            }
        }
        BuildLogFormat::Pytest => {
            if pytest_outcome(trimmed) == Some("PASSED") {
                Some(RoutineFamily::PytestPass)
            } else if is_pytest_progress(trimmed) {
                Some(RoutineFamily::PytestProgress)
            } else {
                None
            }
        }
        BuildLogFormat::Npm => {
            if trimmed.starts_with("npm http fetch ") && is_successful_http_fetch(trimmed) {
                Some(RoutineFamily::NpmFetch)
            } else if is_spinner(trimmed) {
                Some(RoutineFamily::NpmSpinner)
            } else {
                None
            }
        }
        BuildLogFormat::Jest => (trimmed.starts_with("PASS ") || trimmed.starts_with('✓'))
            .then_some(RoutineFamily::JestPass),
        BuildLogFormat::Go => {
            if trimmed.starts_with("go: downloading ") {
                Some(RoutineFamily::GoDownload)
            } else if trimmed.starts_with("ok  \t") || trimmed.starts_with("--- PASS:") {
                Some(RoutineFamily::GoPass)
            } else {
                None
            }
        }
        BuildLogFormat::Unittest => {
            (unittest_outcome(trimmed) == Some("ok")).then_some(RoutineFamily::UnittestPass)
        }
        BuildLogFormat::Make => is_compiler_command(trimmed).then_some(RoutineFamily::MakeCompile),
        BuildLogFormat::Generic => generic_progress_template(trimmed)
            .is_some_and(|template| generic_templates.contains(&template))
            .then_some(RoutineFamily::Generic),
    }
}

fn starts_any(value: &str, prefixes: &[&str]) -> bool {
    prefixes.iter().any(|prefix| value.starts_with(prefix))
}

fn is_successful_http_fetch(line: &str) -> bool {
    let mut parts = line.split_ascii_whitespace();
    if parts.next() != Some("npm") || parts.next() != Some("http") || parts.next() != Some("fetch")
    {
        return false;
    }
    let Some(method) = parts.next() else {
        return false;
    };
    if method.is_empty() || !method.bytes().all(|byte| byte.is_ascii_uppercase()) {
        return false;
    }
    let Some(status) = parts.next() else {
        return false;
    };
    status.len() == 3 && status.starts_with('2') && status.bytes().all(|byte| byte.is_ascii_digit())
}

fn is_spinner(line: &str) -> bool {
    !line.is_empty()
        && line.chars().count() <= 3
        && line
            .chars()
            .all(|character| ('\u{2800}'..='\u{28ff}').contains(&character))
}

fn is_pytest_summary(line: &str, lower: &str) -> bool {
    lower.contains(" in ")
        && [
            " passed", " failed", " skipped", " xfailed", " xpassed", " error",
        ]
        .iter()
        .any(|outcome| lower.contains(outcome))
        && (line.starts_with('=') || line.chars().next().is_some_and(|c| c.is_ascii_digit()))
}

fn pytest_outcome(line: &str) -> Option<&str> {
    let (_, test) = line.split_once("::")?;
    let body = pytest_progress_prefix(test).unwrap_or(test);
    // Parameter IDs are opaque: even an unmatched '[' or ']' is valid.
    // Read the outcome from the right, never from inside an ID or reason.
    let has_reason = body.ends_with(')');
    let result = if has_reason {
        body.rsplit_once(" (")?.0
    } else {
        body
    };
    let (node, outcome) = result.rsplit_once(char::is_whitespace)?;
    let node = node.trim_end();
    if node.is_empty()
        || (!node.ends_with(']') && (node.contains('[') || node.contains(char::is_whitespace)))
    {
        return None;
    }
    match outcome {
        "PASSED" if !has_reason => Some(outcome),
        "FAILED" | "SKIPPED" | "XFAIL" | "XPASS" => Some(outcome),
        _ => None,
    }
}

fn unittest_outcome(line: &str) -> Option<&str> {
    let (description, outcome) = line.rsplit_once(" ... ")?;
    let (method, case) = description.strip_suffix(')')?.split_once(" (")?;
    // Require a test identity, not prose or a Django migration ending in OK.
    if !(method.starts_with("test") || method == "runTest")
        || !method.chars().all(|c| c.is_alphanumeric() || c == '_')
        || !case.contains('.')
        || !case
            .split('.')
            .all(|part| !part.is_empty() && part.chars().all(|c| c.is_alphanumeric() || c == '_'))
    {
        return None;
    }
    (matches!(
        outcome,
        "ok" | "FAIL" | "ERROR" | "expected failure" | "unexpected success"
    ) || outcome.starts_with("skipped "))
    .then_some(outcome)
}

fn is_unittest_run_summary(line: &str) -> bool {
    let Some(rest) = line.strip_prefix("Ran ") else {
        return false;
    };
    let Some((count, rest)) = rest.split_once(' ') else {
        return false;
    };
    let Some(duration) = rest
        .strip_prefix("tests in ")
        .or_else(|| rest.strip_prefix("test in "))
        .and_then(|duration| duration.strip_suffix('s'))
    else {
        return false;
    };
    !count.is_empty()
        && count.bytes().all(|byte| byte.is_ascii_digit())
        && duration.trim_end().parse::<f64>().is_ok()
}

fn pytest_progress_prefix(line: &str) -> Option<&str> {
    let (prefix, progress) = line.rsplit_once('[')?;
    let progress = progress.strip_suffix(']')?.trim();
    let valid = match progress.strip_suffix('%') {
        Some(number) => number.parse::<u8>().is_ok_and(|number| number <= 100),
        None => progress.split_once('/').is_some_and(|(current, total)| {
            !current.is_empty()
                && !total.is_empty()
                && current.bytes().all(|byte| byte.is_ascii_digit())
                && total.bytes().all(|byte| byte.is_ascii_digit())
                && current
                    .parse::<u64>()
                    .ok()
                    .zip(total.parse::<u64>().ok())
                    .is_some_and(|(current, total)| total > 0 && current <= total)
        }),
    };
    valid.then(|| prefix.trim_end())
}

fn is_pytest_progress(line: &str) -> bool {
    let Some(progress) = pytest_progress_prefix(line) else {
        return false;
    };
    let outcomes = progress
        .rsplit_once(char::is_whitespace)
        .map_or(progress, |(_, outcomes)| outcomes);
    !outcomes.is_empty()
        && outcomes
            .chars()
            .all(|character| matches!(character, '.' | 's' | 'S'))
}

fn is_compiler_command(line: &str) -> bool {
    starts_any(line, &["cc ", "gcc ", "clang ", "c++ ", "g++ "])
        && (line.contains(" -c ") || line.contains(" -o "))
}

fn is_go_diagnostic(line: &str) -> bool {
    let Some(position) = line.find(".go:") else {
        return false;
    };
    let rest = &line[position + 4..];
    let Some((line_number, rest)) = rest.split_once(':') else {
        return false;
    };
    !line_number.is_empty()
        && line_number.bytes().all(|byte| byte.is_ascii_digit())
        && rest.split_once(':').is_some_and(|(column, _)| {
            !column.is_empty() && column.bytes().all(|byte| byte.is_ascii_digit())
        })
}

fn is_c_diagnostic(line: &str) -> bool {
    [".c:", ".cc:", ".cpp:", ".cxx:", ".h:", ".hpp:"]
        .iter()
        .any(|extension| {
            let Some(position) = line.find(extension) else {
                return false;
            };
            let rest = &line[position + extension.len()..];
            rest.split_once(':').is_some_and(|(line_number, _)| {
                !line_number.is_empty() && line_number.bytes().all(|byte| byte.is_ascii_digit())
            })
        })
}

#[cfg(test)]
mod tests;
