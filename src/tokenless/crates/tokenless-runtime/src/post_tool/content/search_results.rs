use super::non_empty_lines;

/// `path:line[:col]:text` listings: at least 3 non-empty lines, and at least
/// 80% of the inspected ones carry a path-like prefix and a line number.
/// A leading `C:\` or `C:/` drive prefix is skipped before locating `:line:`,
/// and Windows C/C++ or Go compiler diagnostic lines are excluded so
/// `build_log` retains ownership without affecting ordinary search matches.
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

pub(in crate::post_tool) fn line_is_search_hit(line: &str) -> bool {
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
    !has_drive_prefix || !is_windows_compiler_diagnostic(path, &rest[digits + 1..])
}

fn is_windows_compiler_diagnostic(path: &str, after_line_colon: &str) -> bool {
    let col_digits = after_line_colon
        .bytes()
        .take_while(u8::is_ascii_digit)
        .count();
    let has_column = col_digits >= 1 && after_line_colon.as_bytes().get(col_digits) == Some(&b':');
    let after_loc = if has_column {
        &after_line_colon[col_digits + 1..]
    } else {
        after_line_colon
    };
    let Some(body) = after_loc.strip_prefix(' ') else {
        return false;
    };
    if body.is_empty() || body.starts_with(char::is_whitespace) {
        return false;
    }
    if has_ascii_suffix_ignore_case(path, ".go") {
        return has_column;
    }
    let is_c_family = [".c", ".cc", ".cpp", ".cxx", ".h", ".hpp"]
        .iter()
        .any(|suffix| has_ascii_suffix_ignore_case(path, suffix));
    is_c_family && is_compiler_severity_prefix(body)
}

fn is_compiler_severity_prefix(body: &str) -> bool {
    let Some((label, message)) = body.split_once(": ") else {
        return false;
    };
    !label.is_empty()
        && !message.trim().is_empty()
        && label
            .split(' ')
            .all(|word| !word.is_empty() && word.bytes().all(|byte| byte.is_ascii_lowercase()))
}

fn has_ascii_suffix_ignore_case(path: &str, suffix: &str) -> bool {
    path.len() >= suffix.len()
        && path.as_bytes()[path.len() - suffix.len()..].eq_ignore_ascii_case(suffix.as_bytes())
}
