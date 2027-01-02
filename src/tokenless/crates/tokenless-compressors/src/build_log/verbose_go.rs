//! Lossless compaction of adjacent `go test -v` start and pass records.

use std::sync::LazyLock;

use regex::Regex;

use super::{LayoutEdit, overlaps_diagnostic, saves_both, scope};

pub(super) const HEADER: &str = "Go passing tests (name<TAB>seconds; each row expands to `=== RUN   {name}` and `--- PASS: {name} ({seconds}s)`): ";

pub(super) fn detect(mut sample: &[String]) -> bool {
    // A package skipped by -run or -skip cannot certify a later, truncated
    // package. Exclude its entire result from detection, not just the head check.
    while let Some((line, rest)) = sample.split_first() {
        if is_preamble(line) {
            sample = rest;
        } else if let Some(rest) = after_filtered_package(sample) {
            sample = rest;
        } else {
            break;
        }
    }
    scope::detect_sampled(
        sample,
        |_| 0,
        |line| run_name(line).is_some(),
        |segment| segment.iter().any(|line| is_package_result(line)),
    )
}

fn after_filtered_package(lines: &[String]) -> Option<&[String]> {
    let [warning, pass, rest @ ..] = lines else {
        return None;
    };
    if warning != "testing: warning: no tests to run" || pass != "PASS" {
        return None;
    }
    let (coverage, rest) = match rest {
        [line, tail @ ..] if filtered_coverage(line) => (Some(line.as_str()), tail),
        _ => (None, rest),
    };
    let (summary, tail) = rest.split_first()?;
    let (package, timing) = summary
        .strip_prefix("ok  \t")?
        .strip_suffix(" [no tests to run]")?
        .split_once('\t')?;
    let elapsed = match coverage {
        Some(value) => timing.strip_suffix(value)?.strip_suffix('\t')?,
        None => timing,
    };
    (is_package_name(package) && is_elapsed(elapsed)).then_some(tail)
}

// Even with no selected tests, package initializers may run. A package
// containing only declarations can instead report no statements at all.
// after_filtered_package also requires the exact report in the ok summary.
fn filtered_coverage(line: &str) -> bool {
    static REPORT: LazyLock<Result<Regex, regex::Error>> = LazyLock::new(|| {
        Regex::new(
            r"\Acoverage: (?:\[no statements\]|(?:100\.0|[1-9]?[0-9]\.[0-9])% of statements(?: in .+)?)\z",
        )
    });
    scope::valid_line(line) && REPORT.as_ref().is_ok_and(|report| report.is_match(line))
}

fn zero_coverage(line: &str) -> bool {
    const ZERO: &str = "coverage: 0.0% of statements";
    line == ZERO
        || line
            .strip_prefix(ZERO)
            .and_then(|suffix| suffix.strip_prefix(" in "))
            .is_some_and(|pattern| !pattern.is_empty() && scope::valid_line(pattern))
}

// A decoder sees any unfenced line starting with HEADER, even if CRLF or
// a trailing tab makes the row count invalid. Do not mix it with new blocks.
pub(super) fn contains_header(lines: &[&str]) -> bool {
    let mut fence = None;
    lines.iter().any(|line| {
        !scope::step_fence(&mut fence, line.trim_end_matches('\n')) && line.starts_with(HEADER)
    })
}

fn is_preamble(line: &str) -> bool {
    if let Some(package) = line
        .strip_prefix("?   \t")
        .and_then(|rest| rest.strip_suffix("\t[no test files]"))
    {
        return is_package_name(package);
    }
    // Go prints the signed decimal seed even for -shuffle=on. Keep the
    // marker for replay, but still require RUN and a package result.
    if let Some(seed) = line.strip_prefix("-test.shuffle ") {
        return scope::valid_line(line) && seed.parse::<i64>().is_ok_and(|n| n.to_string() == seed);
    }
    // With -cover a package without tests may only report its coverage.
    if let Some((package, coverage)) = line.strip_prefix('\t').and_then(|s| s.split_once("\t\t")) {
        return is_package_name(package) && zero_coverage(coverage);
    }
    scope::valid_line(line)
        && (line.trim().is_empty()
            || line.starts_with("$ go test ")
            || line.starts_with("go: downloading ")
            || scope::is_exit_anchor(line)
            || line.strip_prefix("# ").is_some_and(is_package_name))
}

fn is_package_name(package: &str) -> bool {
    !package.is_empty()
        && package
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || matches!(byte, b'/' | b'.' | b'-' | b'_'))
}

fn is_package_result(line: &str) -> bool {
    let Some((package, elapsed)) = line
        .strip_prefix("ok  \t")
        .or_else(|| line.strip_prefix("FAIL\t"))
        .and_then(|result| result.split_once('\t'))
    else {
        return false;
    };
    !package.is_empty()
        && scope::valid_line(package)
        && elapsed.split('\t').next().is_some_and(is_elapsed)
}

fn is_elapsed(value: &str) -> bool {
    value == "(cached)" || seconds(value).is_some()
}

fn seconds(value: &str) -> Option<&str> {
    let value = value.strip_suffix('s')?;
    let (whole, fraction) = value.split_once('.')?;
    (!whole.is_empty()
        && !fraction.is_empty()
        && whole.bytes().all(|byte| byte.is_ascii_digit())
        && fraction.bytes().all(|byte| byte.is_ascii_digit()))
    .then_some(value)
}

// Go identifiers allow Unicode letters and decimal digits. Match the
// complete name so subtests and field separators never enter a compact row.
static IDENTIFIER: LazyLock<Result<Regex, regex::Error>> =
    LazyLock::new(|| Regex::new(r"\A[\p{L}\p{Nd}_]+\z"));

fn run_name(line: &str) -> Option<&str> {
    let name = line.strip_prefix("=== RUN   ")?;
    if !scope::valid_line(line) || !(name.starts_with("Test") || name.starts_with("Example")) {
        return None;
    }
    // Avoid initializing the Unicode matcher for ASCII-only logs.
    let valid = if name.is_ascii() {
        name.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    } else {
        IDENTIFIER.as_ref().ok()?.is_match(name)
    };
    valid.then_some(name)
}

fn passing_record<'a>(lines: &[&'a str]) -> Option<(&'a str, &'a str)> {
    let [started, passed, ..] = lines else {
        return None;
    };
    let name = run_name(scope::complete(started)?)?;
    let (passed_name, duration) = scope::complete(passed)?
        .strip_prefix("--- PASS: ")?
        .strip_suffix(')')?
        .split_once(" (")?;
    (passed_name == name).then_some((name, seconds(duration)?))
}

pub(super) fn plan(lines: &[&str], diagnostic_mask: &[bool]) -> Vec<LayoutEdit> {
    let mut edits = Vec::new();
    let mut open_fence = None;
    let mut index = 0;
    while index < lines.len() && edits.len() < scope::MAX_EDITS {
        let line = lines[index].trim_end_matches('\n');
        if scope::step_fence(&mut open_fence, line) {
            index += 1;
            continue;
        }

        let start = index;
        let mut rows = String::new();
        let mut bytes = 0;
        for _ in 0..scope::MAX_ROWS {
            let Some((name, duration)) = passing_record(&lines[index..]) else {
                break;
            };
            let record_bytes = lines[index].len() + lines[index + 1].len();
            if overlaps_diagnostic(diagnostic_mask, index..index + 2)
                || bytes + record_bytes > scope::MAX_BYTES
            {
                break;
            }
            rows.push_str(name);
            rows.push('\t');
            rows.push_str(duration);
            rows.push('\n');
            index += 2;
            bytes += record_bytes;
        }
        if start == index {
            index += 1;
            continue;
        }
        let replacement = format!("{HEADER}{} rows\n{rows}", (index - start) / 2);
        if saves_both(&lines[start..index].concat(), &replacement) {
            edits.push(LayoutEdit {
                start,
                end: index,
                replacement,
            });
        }
    }
    edits
}
