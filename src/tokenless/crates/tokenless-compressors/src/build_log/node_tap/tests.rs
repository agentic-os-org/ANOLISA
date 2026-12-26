use tokenless_ccr::{InMemoryStore, RecoveryMethod, StashStore};

use crate::{BuildLogCompressor, BuildLogMode, BuildLogOperation, Recoverability};

use super::{HEADER, HEADER_NO_TYPE};

fn passed(number: &str, duration: &str, name: &str) -> String {
    format!(
        "# Subtest: {name}\nok {number} - {name}\n  ---\n  duration_ms: {duration}\n  type: 'test'\n  ...\n"
    )
}

const SUMMARY: &str = "1..6\n# tests 6\n# suites 0\n# pass 4\n# fail 1\n# cancelled 0\n\
                      # skipped 1\n# todo 0\n# duration_ms 123.00\n";
const FAILURE: &str = "# Subtest: rejects invalid input\nnot ok 3 - rejects invalid input\n  ---\n\
                      \x20 failureType: 'testCodeFailure'\n  error: 'AssertionError'\n\
                      \x20 expected: 'valid'\n  actual: 'unknown'\n  stack: |-\n\
                      \x20   at failure (fixture.test.mjs:30:11)\n  ...\n";
const SKIP: &str = "# Subtest: optional backend\nok 4 - optional backend # SKIP disabled\n  ---\n\
                   \x20 duration_ms: 0.7\n  type: 'test'\n  ...\n";

#[path = "../../../tests/common/node_tap_oracle.rs"]
mod oracle;

#[test]
fn supports_node20_duration_only_records_and_keeps_layout_transitions() {
    let mut untyped_run = passed("1", "0.005", "uses the older TAP reporter");
    untyped_run.push_str(&passed("2", "000.2300", "keeps the measured precision"));
    let untyped_run = untyped_run.replace("  type: 'test'\n", "");

    let typed_run = format!(
        "{}{}",
        passed("3", "2", "uses the newer TAP reporter"),
        passed("4", "1.4", "stores the complete name"),
    );
    let summary = "1..4\n# tests 4\n# suites 0\n# pass 4\n# fail 0\n# cancelled 0\n\
                   # skipped 0\n# todo 0\n# duration_ms 18.84\n";
    for typed in [true, false] {
        let input = format!("TAP version 13\n{untyped_run}{typed_run}{summary}");
        let input = if typed {
            input
        } else {
            input.replace("  type: 'test'\n", "")
        };
        for newline in ["\n", "\r\n"] {
            let original = input.replace('\n', newline);
            assert!(BuildLogCompressor::detect(&original));
            let result =
                BuildLogCompressor.compress_with_recovery(&original, None, &RecoveryMethod::None);
            assert_eq!(result.operations, [BuildLogOperation::Reduction]);
            assert_eq!(result.recoverability, Recoverability::Lossless);
            assert_eq!(result.output.matches(HEADER_NO_TYPE).count(), 1);
            assert_eq!(result.output.matches(HEADER).count(), usize::from(typed));
            assert!(result.stash_writes.is_empty());
            assert_eq!(oracle::decode(&result.output), original);
            assert_eq!(
                BuildLogCompressor
                    .compress_with_recovery(&result.output, None, &RecoveryMethod::None)
                    .output,
                result.output
            );
        }
    }
}

#[test]
fn round_trips_passing_runs_around_failures_without_a_recovery_channel() {
    let input = format!(
        "TAP version 13\n{}{}{FAILURE}{SKIP}{}{THE_LAST}{SUMMARY}",
        passed("1", "2.0500", "covers a quoted \"é\" fixture"),
        passed("2", "1", "maintains item order"),
        passed("5", "0.5", "uses explicit diagnostics"),
        THE_LAST = passed("6", "0.220", "handles an escaped \\t in the name"),
    );
    for newline in ["\n", "\r\n"] {
        let original = input.replace('\n', newline);
        let stash = InMemoryStore::new();
        assert!(BuildLogCompressor::detect(&original));
        let result = BuildLogCompressor.compress_with_options(
            &original,
            Some(&stash),
            &RecoveryMethod::None,
            BuildLogMode::DiagnosticFailure,
        );
        assert_eq!(result.operations, [BuildLogOperation::Reduction]);
        assert_eq!(result.recoverability, Recoverability::Lossless);
        assert!(result.stash_writes.is_empty());
        assert_eq!(stash.len(), 0);
        assert_eq!(result.output.matches(HEADER).count(), 2);
        assert!(result.output.contains(&FAILURE.replace('\n', newline)));
        assert!(result.output.contains(&SKIP.replace('\n', newline)));
        assert!(result.output.ends_with(&SUMMARY.replace('\n', newline)));

        assert_eq!(oracle::decode(&result.output), original);
        assert_eq!(
            BuildLogCompressor
                .compress_with_recovery(&result.output, Some(&stash), &RecoveryMethod::Shell)
                .output,
            result.output
        );
        assert_eq!(stash.len(), 0);
    }
}

#[test]
fn leaves_other_tap_records_and_unfinished_documents_verbatim() {
    let valid = passed("1", "5.25", "checks a named fixture");
    let todo = valid.replace(
        "ok 1 - checks a named fixture",
        "ok 1 - checks a named fixture # TODO follow-up",
    );
    let unknown_metadata = valid.replace("type: 'test'", "type: 'suite'");
    let diagnostic = valid.replace("  ...\n", "  note: 'custom'\n  ...\n");
    let fenced = format!("TAP version 13\n~~~text\n{valid}~~~\n{SUMMARY}");
    let dangling = format!("TAP version 13\n{valid}");
    let bailout = format!("TAP version 13\n{valid}Bail out! aborted\n{SUMMARY}");
    let embedded = format!("Documentation sample\nTAP version 13\n{valid}{SUMMARY}");
    let stash = InMemoryStore::new();

    for input in [
        format!("TAP version 13\n{todo}{SUMMARY}"),
        format!("TAP version 13\n{unknown_metadata}{SUMMARY}"),
        format!("TAP version 13\n{diagnostic}{SUMMARY}"),
        fenced,
        dangling,
        bailout,
        embedded,
    ] {
        let result = BuildLogCompressor.compress(&input, Some(&stash));
        assert_eq!(result.output, input);
        assert!(result.stash_writes.is_empty());
    }
    assert_eq!(stash.len(), 0);
}

#[test]
fn preserves_host_framing_and_expands_only_the_counted_rows() {
    let passing: String = (1..=4)
        .map(|number| passed(&number.to_string(), "1.2300", "uses a reporting fixture"))
        .collect();
    let annotation = "[\"unrelated\",\"json\",\"row\"]\n";
    let summary = SUMMARY
        .replace("1..6", "1..4")
        .replace("# tests 6", "# tests 4")
        .replace("# fail 1", "# fail 0")
        .replace("# skipped 1", "# skipped 0");
    let native = format!("TAP version 13\n{passing}{annotation}{summary}");
    for wrapped in [
        format!("$ node --test\n\n{native}Exit code: 0"),
        format!("++ NODE_OPTIONS=--no-warnings node --test\n{native}\n"),
        format!("{native}Host captured test output\nExit status: 0\n"),
        native.trim_end_matches('\n').to_string(),
    ] {
        for newline in ["\n", "\r\n"] {
            let input = wrapped.replace('\n', newline);
            assert!(BuildLogCompressor::detect(&input));
            let result =
                BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
            assert_eq!(result.operations, [BuildLogOperation::Reduction]);
            assert_eq!(result.recoverability, Recoverability::Lossless);
            assert!(result.stash_writes.is_empty());
            assert!(result.output.contains(&format!("{HEADER} {{\"rows\":4}}")));
            assert_eq!(oracle::decode(&result.output), input);
        }
    }
}

#[test]
fn leaves_nested_tap_and_indented_bailouts_untouched() {
    let passing: String = (1..=4)
        .map(|number| passed(&number.to_string(), "1.23", "covers a complete block"))
        .collect();
    for marker in ["    TAP version 13\n", "  Bail out! nested test aborted\n"] {
        let input = format!("TAP version 13\n{passing}{marker}{SUMMARY}");
        let result = BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
        assert_eq!(result.output, input);
        assert!(result.operations.is_empty());
    }
}

#[test]
fn leaves_literal_blocks_in_host_trailers_untouched() {
    let passes: String = (1..=4)
        .map(|i| passed(&i.to_string(), "1.25", "writes a complete test record"))
        .collect();
    let summary = "1..4\n# tests 4\n# suites 0\n# pass 4\n# fail 0\n# cancelled 0\n\
                   # skipped 0\n# todo 0\n# duration_ms 18.84\n";
    let native = format!("TAP version 13\n{passes}{summary}");
    for header in [HEADER, HEADER_NO_TYPE] {
        let block = format!("{header} {{\"rows\":1}}\n[\"1\",\"0.04\",\"previous run\"]");
        for trailer in [header, &block] {
            let input = format!("{native}Previous output:\n{trailer}");
            let result =
                BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
            assert!(result.operations.is_empty(), "{trailer}");
            assert_eq!(result.output, input);
        }
    }
}
