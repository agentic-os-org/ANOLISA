//! Replay captured MSBuild console output through the public BuildLog API.

use std::{fs, path::PathBuf};

use tokenless_ccr::RecoveryMethod;
use tokenless_compressors::{BuildLogCompressor, BuildLogOperation, Recoverability};

mod common;
#[path = "common/msbuild_oracle.rs"]
mod msbuild_oracle;

use common::build_log_harness as harness;
use common::ctest_oracle;
use msbuild_oracle::{REFERENCE_PREFIX, decode};

fn fixtures() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/build_logs/msbuild")
}

const CAPTURES: [&str; 4] = [
    "classic-warnings-normal",
    "classic-failure-normal",
    "classic-warnings-summary",
    "classic-failure-summary",
];

#[test]
fn native_captures_match_provenance_and_goldens() {
    let fixtures = fixtures();
    harness::verify_provenance_digests(&fixtures, CAPTURES.len());
    for name in CAPTURES {
        let input = fs::read_to_string(fixtures.join(format!("{name}.txt"))).unwrap();
        let expected = fs::read_to_string(fixtures.join(format!("{name}.expected.txt"))).unwrap();
        let output = harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
        assert_eq!(output, expected, "{name}");

        let crlf = input.replace('\n', "\r\n");
        let no_recovery =
            BuildLogCompressor.compress_with_recovery(&crlf, None, &RecoveryMethod::None);
        assert_eq!(no_recovery.operations, [BuildLogOperation::Reduction]);
        assert_eq!(no_recovery.recoverability, Recoverability::Lossless);
        assert!(no_recovery.stash_writes.is_empty());
        assert_eq!(decode(&no_recovery.output), crlf);
    }
}

#[test]
fn completed_summary_preserves_a_host_exit_status() {
    let fixture = fixtures().join("classic-failure-normal.txt");
    let raw = fs::read_to_string(&fixture).unwrap();
    let golden =
        fs::read_to_string(fixture.with_file_name("classic-failure-normal.expected.txt")).unwrap();
    for status in ["Exit code: 1\n", "Exit status: 1"] {
        let input = format!("{raw}{status}");
        let result = harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
        assert_eq!(result, format!("{golden}{status}"));
    }
    let unrelated_tail = format!("{raw}Beginning another build\n");
    let result = harness::check_lossless(
        &unrelated_tail,
        REFERENCE_PREFIX,
        false,
        str::to_owned,
        decode,
    );
    assert_eq!(result, unrelated_tail);
}

#[test]
fn repeated_diagnostics_restore_each_original_line_ending() {
    let raw = fs::read_to_string(fixtures().join("classic-warnings-summary.txt")).unwrap();
    let (diagnostics, repeated) = raw.split_once("\n\n").unwrap();
    assert_eq!(diagnostics, repeated.trim_end_matches('\n'));
    let mixed: String = diagnostics
        .lines()
        .enumerate()
        .map(|(index, line)| format!("{line}{}", if index % 2 == 0 { "\r\n" } else { "\n" }))
        .collect();
    let input = format!("{mixed}\n{mixed}");
    harness::check_lossless(&input, REFERENCE_PREFIX, true, str::to_owned, decode);
}

#[test]
fn incomplete_msbuild_output_does_not_displace_ctest() {
    let ctest = include_str!("fixtures/build_logs/ctest/brotli_serial.txt");
    let diagnostics = fs::read_to_string(fixtures().join("classic-warnings-summary.txt")).unwrap();
    let first_warning = diagnostics.lines().next().unwrap();
    let combined = format!("{ctest}\n{first_warning}\nBuild succeeded.\nExit code: 0\n");
    let output = harness::check_lossless(
        &combined,
        "CTest templates (",
        true,
        ctest_oracle::strip_sgr,
        ctest_oracle::decode,
    );
    assert!(!output.contains(REFERENCE_PREFIX));
    assert!(output.ends_with(&format!(
        "{first_warning}\nBuild succeeded.\nExit code: 0\n"
    )));
}
