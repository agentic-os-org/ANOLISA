//! Reconstruct the documented Node TAP compact records independently.

const TYPED: &str = "Node TAP passing tests (number, duration_ms, name):";
const DURATION_ONLY: &str =
    "Node TAP passing tests without type lines (number, duration_ms, name):";

pub fn decode(output: &str) -> String {
    let mut restored = String::new();
    let mut rows = output.split_inclusive('\n');
    while let Some(line) = rows.next() {
        let (metadata, has_type) = if let Some(meta) = line.strip_prefix(TYPED) {
            (meta, true)
        } else if let Some(meta) = line.strip_prefix(DURATION_ONLY) {
            (meta, false)
        } else {
            restored.push_str(line);
            continue;
        };
        let metadata: serde_json::Value = serde_json::from_str(metadata).unwrap();
        let count = metadata["rows"].as_u64().expect("missing TAP row count");
        assert!((1..=256).contains(&count));
        let eol = if line.ends_with("\r\n") { "\r\n" } else { "\n" };
        for _ in 0..count {
            let row = rows.next().expect("truncated TAP block");
            let (number, duration, name): (String, String, String) =
                serde_json::from_str(row).unwrap();
            restored.push_str(&format!(
                "# Subtest: {name}{eol}ok {number} - {name}{eol}  ---{eol}  duration_ms: {duration}{eol}"
            ));
            if has_type {
                restored.push_str("  type: 'test'");
                restored.push_str(eol);
            }
            restored.push_str("  ...");
            restored.push_str(eol);
        }
    }
    restored
}
