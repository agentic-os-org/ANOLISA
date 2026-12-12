//! Verify native pytest log captures against the public BuildLog API.

use std::{fs, path::PathBuf};

use tokenless_ccr::RecoveryMethod;

mod common;
#[path = "common/pytest_oracle.rs"]
mod pytest_oracle;

use common::build_log_harness as harness;
use pytest_oracle::{PREFIX, decode};

#[test]
fn native_captures_expand_under_both_line_endings() {
    let dir =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/build_logs/pytest_verbose");
    harness::verify_provenance_digests(&dir, 2);
    for name in ["passing-verbose.txt", "mixed-verbose.txt"] {
        let captured = fs::read_to_string(dir.join(name)).unwrap();
        let golden = fs::read_to_string(dir.join(name.replace(".txt", ".expected.txt"))).unwrap();
        for newline in ["\n", "\r\n"] {
            let input = captured.replace('\n', newline);
            let output = harness::check_lossless_with_recovery(
                &input,
                PREFIX,
                true,
                str::to_owned,
                decode,
                &RecoveryMethod::None,
            );
            assert_eq!(output, golden.replace('\n', newline), "{name}");
            if name.starts_with("mixed") {
                for marker in [" FAILED ", " SKIPPED ", " XFAIL ", " XPASS "] {
                    let row = input.lines().find(|line| line.contains(marker)).unwrap();
                    assert!(output.contains(row), "{marker}");
                }
                let heading = input.find(" FAILURES ").unwrap();
                let boundary = input[..heading].rfind('\n').unwrap();
                assert!(output.ends_with(&input[boundary..]));
            }
        }
    }
}
