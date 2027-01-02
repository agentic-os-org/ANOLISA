//! Reconstructs Go passing records from the documented block format.

use std::fmt::Write as _;

pub const HEADER: &str = "Go passing tests (name<TAB>seconds; each row expands to `=== RUN   {name}` and `--- PASS: {name} ({seconds}s)`): ";

/// Decode compact rows without using the producer's recognizers or format constants.
pub fn decode(input: &str) -> String {
    let mut output = String::new();
    let mut lines = input.split_inclusive('\n');
    let mut fence = None;
    while let Some(line) = lines.next() {
        let trimmed = line.trim_start();
        let mark = trimmed
            .as_bytes()
            .first()
            .copied()
            .filter(|&byte| matches!(byte, b'`' | b'~'));
        if let Some(mark) = mark {
            let length = trimmed.bytes().take_while(|&byte| byte == mark).count();
            match fence {
                Some((opening_mark, opening_length))
                    if mark == opening_mark
                        && length >= opening_length
                        && trimmed[length..].trim().is_empty() =>
                {
                    fence = None;
                    output.push_str(line);
                    continue;
                }
                None if length >= 3 => fence = Some((mark, length)),
                _ => {}
            }
        }
        if let Some(rows) = line.strip_prefix(HEADER).filter(|_| fence.is_none()) {
            let count: usize = rows.strip_suffix(" rows\n").unwrap().parse().unwrap();
            for _ in 0..count {
                let fields = lines.next().unwrap().strip_suffix('\n').unwrap();
                let (name, seconds) = fields.split_once('\t').unwrap();
                assert!(!seconds.contains('\t'));
                writeln!(output, "=== RUN   {name}").unwrap();
                writeln!(output, "--- PASS: {name} ({seconds}s)").unwrap();
            }
        } else {
            output.push_str(line);
        }
    }
    output
}
