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

    /// Recognizes one numbered search record using the compressor's path grammar.
    ///
    /// Only explicit search routes and API responses enable drive paths in PostTool.
    #[must_use]
    pub fn is_numbered_record(&self, line: &str, allow_drive_paths: bool) -> bool {
        split_numbered_record(line)
            .is_some_and(|(path, _)| allow_drive_paths || !path.contains(':'))
    }

    /// Returns a smaller, byte-reversible view, or no candidate.
    ///
    /// Supports plain path lists and at least three numbered matches. A numbered
    /// record accepts an absolute drive path or a colon-free path with `/` or `.`.
    /// Unsupported records reject the whole input. Row suffixes, including
    /// line numbers and line endings, are copied verbatim. Consecutive
    /// identical paths share a JSON-quoted header.
    #[must_use]
    pub fn compress(&self, input: &str) -> Option<String> {
        if let Some(output) = self.compress_paths(input) {
            return Some(output);
        }
        let mut output = String::from(HEADER);
        let mut previous_path = None;
        let mut records = 0;
        for line in input.split_inclusive('\n') {
            let (path, suffix) = split_numbered_record(line)?;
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

fn split_numbered_record(line: &str) -> Option<(&str, &str)> {
    // The drive colon is part of an absolute path, before the line-number delimiter.
    let drive_path = matches!(
        line.as_bytes(),
        [letter, b':', b'/' | b'\\', ..] if letter.is_ascii_alphabetic()
    );
    let start = if drive_path { 2 } else { 0 };
    let (path_tail, suffix) = line[start..].split_once(':')?;
    let path = &line[..start + path_tail.len()];
    let path_like = if drive_path {
        path_tail.len() > 1
    } else {
        path.contains('/') || path.contains('.')
    };
    if !path_like || path.contains(['\r', '\n']) {
        return None;
    }
    let (number, _) = suffix.split_once(':')?;
    (!number.is_empty() && number.bytes().all(|byte| byte.is_ascii_digit()))
        .then_some((path, suffix))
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
    fn windows_numbered_search_round_trips_absolute_paths() {
        let paths = [
            r"E:\source tree\components\中文 模块\Makefile",
            "d:/source tree/components/second/main.rs",
            r"E:\source tree\components\中文 模块\Makefile",
        ];
        let mut input = String::new();
        for path in paths {
            for (number, body) in [
                ("001", "  needle: value  "),
                ("2", "File=\"quoted row\""),
                ("30", ""),
                ("4", "15: column and text"),
            ] {
                input.push_str(&format!("{path}:{number}:{body}\r\n"));
            }
        }
        input.truncate(input.len() - 2);
        let candidate = SearchResultsCompressor.compress(&input).unwrap();
        assert_eq!(restore(&candidate), input);
        assert_eq!(candidate.matches("\nFile=").count(), 3);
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
            "C:relative\\file.rs:1:body\n",
            "C:\\:1:body\n",
            "C:\\source\\file.rs:stream:1:body\n",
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
}
