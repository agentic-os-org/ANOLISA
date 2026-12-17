use super::non_empty_lines;

/// `path:line[:col]:text` listings: at least 3 non-empty lines, and at least
/// 80% of the inspected ones carry a path-like prefix and a line number.
/// A leading `C:\` or `C:/` drive prefix is skipped before locating `:line:`,
/// and compiler diagnostic lines (`path:line[:col]: warning:/error:/...`) are
/// excluded so `build_log` retains ownership.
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
    let bytes = line.as_bytes();
    // Windows drive prefixes contain a colon before the path/line separator.
    // Skip that colon only when it has the conventional `C:\` or `C:/` form.
    let has_drive_prefix = bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && matches!(bytes[2], b'\\' | b'/');
    let colon_search_start = if has_drive_prefix { 2 } else { 0 };
    let Some(relative_colon) = line[colon_search_start..].find(':') else {
        return false;
    };
    let colon = colon_search_start + relative_colon;
    let path = &line[..colon];
    // Require a path-looking prefix so `12:30:00` timestamps do not match.
    let has_path_shape = has_drive_prefix || path.contains('/') || path.contains('.');
    if path.is_empty() || !has_path_shape {
        return false;
    }
    let rest = &line[colon + 1..];
    let digits = rest.bytes().take_while(u8::is_ascii_digit).count();
    if digits == 0 || rest.as_bytes().get(digits) != Some(&b':') {
        return false;
    }
    !is_compiler_diagnostic_body(&rest[digits + 1..])
}

fn is_compiler_diagnostic_body(after_line_colon: &str) -> bool {
    let col_digits = after_line_colon
        .bytes()
        .take_while(u8::is_ascii_digit)
        .count();
    let after_col = if col_digits >= 1 && after_line_colon.as_bytes().get(col_digits) == Some(&b':')
    {
        &after_line_colon[col_digits + 1..]
    } else {
        after_line_colon
    };
    let trimmed = after_col.trim_start_matches(' ');
    ["warning:", "error:", "fatal error:", "note:"]
        .iter()
        .any(|prefix| trimmed.starts_with(prefix))
}
