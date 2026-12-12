//! Lossless compaction of adjacent `go test -v` start and pass records.

use super::{LayoutEdit, overlaps_diagnostic, saves_both, scope};

pub(super) const HEADER: &str = "Go passing tests (name<TAB>seconds; each row expands to `=== RUN   {name}` and `--- PASS: {name} ({seconds}s)`): ";

pub(super) fn detect(sample: &[String]) -> bool {
    scope::detect_sampled(
        sample,
        |head| head.iter().take_while(|line| is_preamble(line)).count(),
        |line| run_name(line).is_some(),
        |segment| segment.iter().any(|line| is_package_result(line)),
    )
}

fn is_preamble(line: &str) -> bool {
    if let Some(package) = line
        .strip_prefix("?   \t")
        .and_then(|rest| rest.strip_suffix("\t[no test files]"))
    {
        return is_package_name(package);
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
        && elapsed
            .split('\t')
            .next()
            .is_some_and(|duration| duration == "(cached)" || seconds(duration).is_some())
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

fn run_name(line: &str) -> Option<&str> {
    let name = line.strip_prefix("=== RUN   ")?;
    (scope::valid_line(line)
        && (name.starts_with("Test") || name.starts_with("Example"))
        && name
            .bytes()
            .all(|byte| byte.is_ascii_alphanumeric() || byte == b'_'))
    .then_some(name)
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
