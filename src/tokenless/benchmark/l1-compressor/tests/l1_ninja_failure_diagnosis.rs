// Copyright 2026 Alibaba Cloud
//
// Licensed under the Apache License, Version 2.0 (the "License");
// you may not use this file except in compliance with the License.
// You may obtain a copy of the License at
//
//     http://www.apache.org/licenses/LICENSE-2.0
//
// Unless required by applicable law or agreed to in writing, software
// distributed under the License is distributed on an "AS IS" BASIS,
// WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
// See the License for the specific language governing permissions and
// limitations under the License.

//! Offline diagnosis rubric for a real failing Ninja build.

use tokenless_bench::metrics::estimate_tokens;
use tokenless_compressors::{
    BuildLogCompressor, BuildLogMode, BuildLogOperation, Recoverability, RecoveryMethod,
};

const RAW: &str = include_str!("../fixtures/ninja_compile_failure.txt");

#[test]
fn ninja_compaction_preserves_compile_failure_diagnosis() {
    const TARGET: &str = "CMakeFiles/diagnostic_demo.dir/src/diagnostic_main.c.o";
    const SOURCE: &str = "src/diagnostic_main.c";

    assert!(BuildLogCompressor::detect(RAW));
    let outcome = BuildLogCompressor.compress_with_options(
        RAW,
        None,
        &RecoveryMethod::None,
        BuildLogMode::DiagnosticFailure,
    );
    let compacted = &outcome.output;

    assert!(outcome.operations.contains(&BuildLogOperation::Reduction));
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(outcome.metrics.omitted_blocks, 0);
    assert_eq!(outcome.metrics.omitted_lines, 0);
    assert!(
        compacted.len() * 100 <= RAW.len() * 45,
        "expected at least 55% byte savings, got {} -> {} bytes",
        RAW.len(),
        compacted.len()
    );

    // Without Stash, both modes use the same lossless Ninja templating here.
    let success = BuildLogCompressor.compress_with_options(
        RAW,
        None,
        &RecoveryMethod::None,
        BuildLogMode::Success,
    );
    assert_eq!(compacted, &success.output);

    let failure_start = RAW
        .find("\nFAILED: ")
        .expect("Ninja failure block in fixture");
    let compacted_start = compacted
        .find("\nFAILED: ")
        .expect("Ninja failure block in compacted output");
    let failure_block = &compacted[compacted_start..];
    assert!(
        failure_block.starts_with(&RAW[failure_start..]),
        "failed target, command, and complete compiler diagnostic must stay together"
    );
    let mut lines = failure_block.lines().skip(1);
    assert_eq!(
        lines.next().map(str::trim_end).unwrap(),
        format!("FAILED: {TARGET}")
    );
    assert_eq!(
        lines.next().unwrap(),
        format!("gcc -fdiagnostics-color=never -c {SOURCE} -o {TARGET}")
    );
    let diagnostic =
        format!("{SOURCE}:2:12: error: 'missing_value' undeclared (first use in this function)");
    assert!(lines.any(|line| line == diagnostic));

    println!(
        "Ninja failure: {} -> {} bytes, {} -> {} estimated tokens (bytes/4 rounded up)",
        RAW.len(),
        compacted.len(),
        estimate_tokens(RAW),
        estimate_tokens(compacted)
    );
}
