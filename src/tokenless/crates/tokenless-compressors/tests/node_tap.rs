//! Verify both Node TAP record layouts with the public BuildLog API.

use std::{fs, path::PathBuf};

use tokenless_ccr::RecoveryMethod;
use tokenless_compressors::BuildLogCompressor;

mod common;
#[path = "common/node_tap_oracle.rs"]
mod node_tap_oracle;

use common::build_log_harness as harness;
use node_tap_oracle::decode;

const PREFIX: &str = "Node TAP passing tests";

#[test]
fn captured_node20_and_node24_reporters_round_trip_with_host_framing() {
    let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/build_logs/node_tap");
    harness::verify_provenance_digests(&dir, 2);
    for (file, exit_code) in [("node20-passing.txt", 0), ("node24-mixed.txt", 1)] {
        let native = fs::read_to_string(dir.join(file)).unwrap();
        let golden = fs::read_to_string(dir.join(file.replace(".txt", ".expected.txt"))).unwrap();
        assert!(BuildLogCompressor::detect(&native), "{file}");
        for eol in ["\n", "\r\n"] {
            let raw = native.replace('\n', eol);
            let framed =
                format!("$ node --test --test-reporter=tap{eol}{raw}Exit code: {exit_code}");
            let expected = format!(
                "$ node --test --test-reporter=tap{eol}{}Exit code: {exit_code}",
                golden.replace('\n', eol)
            );
            let output = harness::check_lossless(&framed, PREFIX, true, str::to_owned, decode);
            assert_eq!(output, expected, "{file}");
            let no_recovery =
                BuildLogCompressor.compress_with_recovery(&framed, None, &RecoveryMethod::None);
            assert_eq!(no_recovery.output, output);
            assert!(no_recovery.stash_writes.is_empty());
            if exit_code != 0 {
                for marker in ["not ok ", "# SKIP", "# TODO"] {
                    let row = framed.lines().find(|line| line.contains(marker)).unwrap();
                    assert!(output.contains(row), "{marker}");
                }
            }
        }
    }
}
