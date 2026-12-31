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
        // A simple import has no strings. Its first '#' starts a comment.
        // Check indentation before splitting so examples stay in prose.
        if line.starts_with(char::is_whitespace) {
            return false;
        }
        let code = line.split_once('#').map_or(line, |(code, _)| code);
        let mut words = code.split_ascii_whitespace();
        let (Some(keyword), Some(module)) = (words.next(), words.next()) else {
            return false;
        };
        if !module.split('.').all(identifier) {
            return false;
        }
        match keyword {
            "import" => {}
            "from" if words.next() == Some("import") && words.next().is_some_and(identifier) => {
                saw_from = true;
            }
            _ => return false,
        }
        if let Some(tail) = words.next()
            && (tail != "as" || !words.next().is_some_and(identifier) || words.next().is_some())
        {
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
