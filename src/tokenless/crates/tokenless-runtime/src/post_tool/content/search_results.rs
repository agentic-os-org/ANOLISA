use super::non_empty_lines;

/// `path:line[:col]:text` listings: at least 3 non-empty lines, and at least
/// 80% of the inspected ones carry a path-like prefix and a line number.
pub(super) fn is_search_results(scan: &str) -> bool {
    let mut total = 0usize;
    let mut hits = 0usize;
    for line in non_empty_lines(scan).take(50) {
        total += 1;
        if line_is_search_hit(line) {
            hits += 1;
        }
    }
    total >= 3 && hits * 10 >= total * 8
}

fn line_is_search_hit(line: &str) -> bool {
    // Windows drive prefixes contain a colon before the path/line separator.
    // Skip that colon only when it has the conventional `C:\` or `C:/` form.
    let separator_start = if line.as_bytes().get(1) == Some(&b':')
        && line
            .as_bytes()
            .get(2)
            .is_some_and(|byte| matches!(byte, b'\\' | b'/'))
    {
        2
    } else {
        0
    };
    let Some(relative_colon) = line[separator_start..].find(':') else {
        return false;
    };
    let colon = separator_start + relative_colon;
    let path = &line[..colon];
    // Require a path-looking prefix so `12:30:00` timestamps do not match.
    if path.is_empty() || !(path.contains(['/', '\\']) || path.contains('.')) {
        return false;
    }
    let rest = &line[colon + 1..];
    let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
    digits >= 1 && rest.as_bytes().get(digits) == Some(&b':')
}

#[cfg(test)]
mod tests {
    use super::is_search_results;

    #[test]
    fn recognizes_search_results_with_windows_drive_paths() {
        let output = concat!(
            r"C:\work\src\main.rs:12:match value {",
            "\n",
            r"D:/repo/lib.rs:7:pub fn run() {}",
            "\n",
            r"C:\work\tests\case.rs:101:assert!(ok);",
        );
        assert!(is_search_results(output));
    }

    #[test]
    fn still_rejects_drive_paths_without_line_numbers() {
        let output = concat!(
            r"C:\work\src\main.rs:match value {",
            "\n",
            r"D:/repo/lib.rs:no line here",
            "\n",
            r"C:\work\tests\case.rs:assert!(ok);",
        );
        assert!(!is_search_results(output));
    }
}
