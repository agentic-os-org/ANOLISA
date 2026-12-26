//! Independently expand the public pytest progress block format.

pub const PREFIX: &str = "Pytest PASSED records (";

pub fn decode(output: &str) -> String {
    let mut rows = output.split_inclusive('\n');
    let mut restored = String::new();
    while let Some(line) = rows.next() {
        let Some(header) = line.strip_prefix(PREFIX) else {
            restored.push_str(line);
            continue;
        };
        let (grammar, data) = header.split_once("): ").expect("missing block metadata");
        assert!(grammar.contains("[suffix,pad,progress]"));
        assert!(grammar.contains("path::suffix + ' PASSED' + pad spaces"));
        assert!(grammar.ends_with("'[' + progress + ']'"));
        let metadata: serde_json::Value = serde_json::from_str(data).expect("invalid block JSON");
        let path = metadata["path"].as_str().expect("missing module path");
        let count = metadata["rows"].as_u64().expect("missing row count");
        assert!((1..=256).contains(&count));
        let newline = if line.ends_with("\r\n") { "\r\n" } else { "\n" };
        for _ in 0..count {
            let row = rows.next().expect("incomplete compact block");
            let (suffix, spaces, progress): (String, usize, String) =
                serde_json::from_str(row).expect("invalid compact row");
            restored.push_str(path);
            restored.push_str("::");
            restored.push_str(&suffix);
            restored.push_str(" PASSED");
            restored.push_str(&" ".repeat(spaces));
            restored.push('[');
            restored.push_str(&progress);
            restored.push(']');
            restored.push_str(newline);
        }
    }
    restored
}
