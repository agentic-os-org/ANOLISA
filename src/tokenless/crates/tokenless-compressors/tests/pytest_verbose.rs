//! Verify native pytest log captures against the public BuildLog API.

use std::{fs, path::PathBuf};

use tokenless_ccr::RecoveryMethod;
use tokenless_compressors::{BuildLogCompressor, BuildLogMode};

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

#[test]
fn keeps_block_headers_in_captured_output_and_host_trailers_literal() {
    let dir =
        PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/build_logs/pytest_verbose");
    let mixed = fs::read_to_string(dir.join("mixed-verbose.txt")).unwrap();
    let golden = fs::read_to_string(dir.join("passing-verbose.expected.txt")).unwrap();
    let start = golden.find(PREFIX).unwrap();
    let block = golden[start..].split("\n\n").next().unwrap();
    let header = block.lines().next().unwrap();
    let summary = mixed.find("=== short test summary").unwrap();
    let insert = mixed[..summary].rfind('\n').unwrap() + 1;
    for literal in [block, header, "Pytest PASSED records (example)"] {
        let captured = format!(
            "{}--- Captured stdout call ---\n{literal}\n{}",
            &mixed[..insert],
            &mixed[insert..]
        );
        let appended = format!("{mixed}{literal}\n");
        for source in [captured, appended] {
            for newline in ["\n", "\r\n"] {
                let input = source.replace('\n', newline);
                let outcome = BuildLogCompressor.compress_with_options(
                    &input,
                    None,
                    &RecoveryMethod::None,
                    BuildLogMode::DiagnosticFailure,
                );
                assert!(outcome.operations.is_empty());
                assert!(outcome.stash_writes.is_empty());
                assert_eq!(outcome.output, input);
            }
        }
    }
}
