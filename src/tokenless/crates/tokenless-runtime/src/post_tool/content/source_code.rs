use super::super::mixed::unfenced_lines;
use super::non_empty_lines;

const SOURCE_MARKERS: &[&str] = &[
    "fn ",
    "pub ",
    "def ",
    "class ",
    "#include",
    "import ",
    "use ",
    "impl ",
    "function ",
    "package ",
];

/// A short module can begin with fewer than five declarations. Require
/// three simple leading imports, including a Python-specific from ... import
/// statement, so a list of instructions like "import data" stays prose.
fn starts_with_python_imports(scan: &str) -> bool {
    fn identifier(word: &str) -> bool {
        word.starts_with(|c: char| c.is_ascii_alphabetic() || c == '_')
            && word.bytes().all(|b| b.is_ascii_alphanumeric() || b == b'_')
    }

    let mut lines = non_empty_lines(scan);
    let mut saw_from = false;
    for _ in 0..3 {
        let Some(line) = lines.next() else {
            return false;
        };
        let line = line.trim_end();
        let module = if let Some(module) = line.strip_prefix("import ") {
            module
        } else if let Some((module, name)) = line
            .strip_prefix("from ")
            .and_then(|tail| tail.split_once(" import "))
        {
            if !identifier(name) {
                return false;
            }
            saw_from = true;
            module
        } else {
            return false;
        };
        if !module.split('.').all(identifier) {
            return false;
        }
    }
    saw_from
}

/// Only unfenced declarations count toward the five-line threshold.
pub(super) fn is_source_code(scan: &str) -> bool {
    if scan.starts_with("#!") || starts_with_python_imports(scan) {
        return true;
    }
    unfenced_lines(scan)
        .filter(|line| {
            let text = line.trim_start();
            SOURCE_MARKERS.iter().any(|marker| text.starts_with(marker))
        })
        .take(5)
        .count()
        == 5
}
