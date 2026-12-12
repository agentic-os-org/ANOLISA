use tokenless_compressors::SearchResultsCompressor;

use super::non_empty_lines;

/// `path:line[:col]:text` listings: at least 3 non-empty lines, and at least
/// 80% of the inspected ones carry a path-like prefix and a line number.
/// The compressor's path grammar keeps timestamps such as `12:30:00` out.
pub(super) fn is_search_results(scan: &str, allow_drive_paths: bool) -> bool {
    let mut total = 0usize;
    let mut hits = 0usize;
    for line in non_empty_lines(scan).take(50) {
        total += 1;
        if SearchResultsCompressor.is_numbered_record(line, allow_drive_paths) {
            hits += 1;
        }
    }
    total >= 3 && hits * 10 >= total * 8
}
