//! Complete search listings with repeated paths or directory prefixes shared.

mod path_list;

use tokenless_protocol::estimate_tokens;

const HEADER: &str = "[Search results grouped by file; all received lines retained]\n";

/// Stateless path sharing for numbered search results and plain path lists.
#[derive(Debug, Clone, Copy, Default)]
pub struct SearchResultsCompressor;

impl SearchResultsCompressor {
    /// Recognizes at least three unambiguous POSIX paths with uniform line endings.
    #[must_use]
    pub fn is_path_list(&self, input: &str) -> bool {
        path_list::parse(input).is_some()
    }

    /// Shares a common directory prefix while retaining every received path byte.
    ///
    /// Returns no candidate for unsupported lists or when the complete encoded
    /// view does not reduce both bytes and estimated tokens. No paths are opened.
    #[must_use]
    pub fn compress_paths(&self, input: &str) -> Option<String> {
        path_list::compress(input)
    }

    /// Returns a smaller, byte-reversible view, or no candidate.
    ///
    /// Supports plain path lists and numbered matches. Numbered matches require
    /// at least three records, each with a Windows drive prefix (`C:\` / `C:/`)
    /// or a path containing `/` or `.` and no extra colon or line ending.
    /// Unsupported records reject the whole input. Row suffixes, including line
    /// numbers and line endings, are copied verbatim; only consecutive identical
    /// paths share a JSON-quoted header.
    #[must_use]
    pub fn compress(&self, input: &str) -> Option<String> {
        if let Some(output) = self.compress_paths(input) {
            return Some(output);
        }
        let mut output = String::from(HEADER);
        let mut previous_path = None;
        let mut records = 0;
        for line in input.split_inclusive('\n') {
            let (path, suffix) = split_numbered_match_path(line)?;
            let has_drive = has_windows_drive_prefix(path);
            let has_path_shape = has_drive || path.contains('/') || path.contains('.');
            if path.is_empty() || !has_path_shape || path.contains(['\r', '\n']) {
                return None;
            }
            let (number, _) = suffix.split_once(':')?;
            if number.is_empty() || !number.bytes().all(|byte| byte.is_ascii_digit()) {
                return None;
            }
            if previous_path != Some(path) {
                output.push_str("File=");
                output.push_str(&serde_json::Value::String(path.to_owned()).to_string());
                output.push('\n');
                previous_path = Some(path);
            }
            output.push_str(suffix);
            records += 1;
            if output.len() >= input.len() {
                return None;
            }
        }
        (records >= 3
            && output.len() < input.len()
            && estimate_tokens(&output) < estimate_tokens(input))
        .then_some(output)
    }
}

fn has_windows_drive_prefix(line: &str) -> bool {
    let bytes = line.as_bytes();
    bytes.len() >= 3
        && bytes[0].is_ascii_alphabetic()
        && bytes[1] == b':'
        && matches!(bytes[2], b'\\' | b'/')
}

fn split_numbered_match_path(line: &str) -> Option<(&str, &str)> {
    let search_start = if has_windows_drive_prefix(line) { 2 } else { 0 };
    let colon = search_start + line[search_start..].find(':')?;
    Some((&line[..colon], &line[colon + 1..]))
}

#[cfg(test)]
mod tests {
    use super::SearchResultsCompressor;

    fn restore(view: &str) -> String {
        let mut lines = view.split_inclusive('\n');
        assert_eq!(
            lines.next(),
            Some("[Search results grouped by file; all received lines retained]\n")
        );
        let mut path = String::new();
        let mut original = String::new();
        for line in lines {
            if let Some(quoted) = line.strip_prefix("File=") {
                path = serde_json::from_str(quoted).unwrap();
            } else {
                assert!(!path.is_empty());
                original.push_str(&path);
                original.push(':');
                original.push_str(line);
            }
        }
        original
    }

    #[test]
    fn preserves_every_byte_and_consecutive_file_order() {
        let paths = [
            "crates/long_directory_name/src/first_file.rs",
            "crates/中文 空格/with_\"quote\\slash.rs",
            "crates/long_directory_name/src/first_file.rs",
        ];
        for ending in ["\n", "\r\n"] {
            for trailing in [true, false] {
                let mut input = String::new();
                for path in paths {
                    for (number, body) in [
                        ("001", "  indented text  "),
                        ("39", "File=\"literal.rs\""),
                        ("12", ""),
                        ("9", "123:content:with:colons"),
                        ("7", "--"),
                        ("2", "Unicode 中文\tvalue"),
                    ] {
                        input.push_str(&format!("{path}:{number}:{body}{ending}"));
                    }
                }
                if !trailing {
                    input.truncate(input.len() - ending.len());
                }
                let candidate = SearchResultsCompressor.compress(&input).unwrap();
                assert_eq!(restore(&candidate), input);
                assert_eq!(candidate.matches("\nFile=").count(), 3);
                assert!(candidate.len() < input.len());
            }
        }
    }

    #[test]
    fn preserves_long_lines_and_mixed_line_endings() {
        let path = "crates/long_directory_name/src/search_records.rs";
        let input = format!(
            "{path}:1:{} decision_code=737\r\n{path}:2:  value  \n{path}:3:last",
            "x".repeat(10_000)
        );
        let candidate = SearchResultsCompressor.compress(&input).unwrap();
        assert!(candidate.contains("decision_code=737\r\n"));
        assert_eq!(restore(&candidate), input);
    }

    #[test]
    fn rejects_the_whole_input_on_an_unsupported_record() {
        let valid = "crates/long_directory_name/file.rs:1:match\n".repeat(8);
        for unsupported in [
            "--\n",
            "crates/long_directory_name/file.rs-2-context\n",
            "1:no path\n",
            "file.rs:no_number:body\n",
            "file.rs::body\n",
            "1:\\source\\file.rs:1:body\n",
            "C:source\\file.rs:1:body\n",
            "folder:with:colon/file.rs:1:body\n",
            "{\"path\":\"file.rs\",\"line\":1}\n",
            "\n",
        ] {
            assert!(
                SearchResultsCompressor
                    .compress(&format!("{valid}{unsupported}"))
                    .is_none()
            );
        }
    }

    #[test]
    fn small_or_path_diverse_results_are_not_expanded() {
        for input in [
            String::new(),
            "x.rs:1:a\nx.rs:2:b\nx.rs:3:c\n".to_owned(),
            "crates/very_long_path/file.rs:1:match\n".repeat(2),
            (0..30)
                .map(|i| format!("crates/unique_directory_{i}/file.rs:{i}:match\n"))
                .collect(),
        ] {
            assert!(SearchResultsCompressor.compress(&input).is_none());
        }
    }

    #[test]
    fn preserves_every_byte_for_windows_drive_paths() {
        let paths = [
            r"C:\work\long_directory_name\src\main.rs",
            "D:/repo/long_directory_name/lib.rs",
            r"C:\work\long_directory_name\Makefile",
        ];
        for ending in ["\n", "\r\n"] {
            for trailing in [true, false] {
                let mut input = String::new();
                for path in paths {
                    for (number, body) in [
                        ("001", "  indented text  "),
                        ("39", "match:with:colons"),
                        ("12", ""),
                        ("2", "Unicode 中文\tvalue"),
                    ] {
                        input.push_str(&format!("{path}:{number}:{body}{ending}"));
                    }
                }
                if !trailing {
                    input.truncate(input.len() - ending.len());
                }
                let candidate = SearchResultsCompressor.compress(&input).unwrap();
                assert_eq!(restore(&candidate), input);
                assert_eq!(candidate.matches("\nFile=").count(), 3);
                assert!(candidate.len() < input.len());
            }
        }
    }
}
