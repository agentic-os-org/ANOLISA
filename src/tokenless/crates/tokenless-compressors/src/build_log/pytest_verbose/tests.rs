use std::ops::RangeInclusive;

use tokenless_ccr::{InMemoryStore, RecoveryMethod, StashStore};

use crate::{BuildLogCompressor, BuildLogMode, BuildLogOperation, Recoverability};

use super::HEADER;

#[path = "../../../tests/common/pytest_oracle.rs"]
mod oracle;

const SESSION: &str = "================ test session starts ================\n";
const DIAGNOSTICS: &str = "================= FAILURES =================\n\n\
                          E AssertionError: fixture expected 0, received 2\n\
                          tests/test_expected.py:17: AssertionError\n";
const FILE: &str =
    "tests/integration adapters/distribution/test_package_inventory_preserves_status.py";
const OTHER_FILE: &str = "tests/benchmark/diagnostic retention/test_results_keep_metadata.py";

fn run(file: &str, cases: RangeInclusive<u8>) -> String {
    cases
        .map(|id| {
            format!("{file}::test_reports_status[sample {id:02} / spaced] PASSED    [{id:3}%]\n")
        })
        .collect()
}

#[test]
fn preserves_crlf_order_paths_progress_and_the_complete_failure_section() {
    let failed = format!("{FILE}::test_expected FAILED [ 51%]\n");
    let skipped = format!("{FILE}::test_backend SKIPPED [ 53%]\n");
    let summary = "======= 1 failed, 24 passed, 1 skipped in 1.20s =======\n";
    let input = format!(
        "{SESSION}collecting ... collected 26 items\n\n{}{failed}{skipped}{}{DIAGNOSTICS}{summary}",
        run(FILE, 3..=14),
        run(OTHER_FILE, 75..=86),
    );

    for newline in ["\n", "\r\n"] {
        let original = input.replace('\n', newline);
        let store = InMemoryStore::new();
        assert!(BuildLogCompressor::detect(&original));
        let result = BuildLogCompressor.compress_with_options(
            &original,
            Some(&store),
            &RecoveryMethod::None,
            BuildLogMode::DiagnosticFailure,
        );
        assert_eq!(result.operations, [BuildLogOperation::Reduction]);
        assert_eq!(result.recoverability, Recoverability::Lossless);
        assert!(result.stash_writes.is_empty());
        assert_eq!(store.len(), 0);
        assert_eq!(result.output.matches(HEADER).count(), 2);
        assert!(
            result
                .output
                .ends_with(&format!("{DIAGNOSTICS}{summary}").replace('\n', newline))
        );
        assert_eq!(oracle::decode(&result.output), original);
        assert_eq!(
            BuildLogCompressor
                .compress_with_options(
                    &result.output,
                    None,
                    &RecoveryMethod::None,
                    BuildLogMode::DiagnosticFailure
                )
                .output,
            result.output
        );
    }
}

#[test]
fn keeps_retrievable_progress_when_a_stash_is_available() {
    let rows = run(FILE, 1..=36);
    let input =
        format!("{SESSION}collected 36 items\n\n{rows}======= 36 passed in 0.05s =======\n");
    let store = InMemoryStore::new();
    let result =
        BuildLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);
    assert_eq!(result.recoverability, Recoverability::Retrievable);
    assert!(!result.output.contains(HEADER));
    assert!(!result.stash_writes.is_empty());
    let original_section = store
        .retrieve(&result.stash_writes[0].key)
        .unwrap()
        .unwrap();
    assert!(input.contains(&original_section));
}

#[test]
fn leaves_incomplete_fenced_and_unfamiliar_progress_verbatim() {
    let rows = run(FILE, 1..=8);
    let complete = format!("{SESSION}collected 8 items\n{rows}===== 8 passed in 0.02s =====\n");
    let fenced = complete.replacen(&rows, &format!("~~~text\n{rows}~~~\n"), 1);
    let bogus = rows.replace("PASSED", "PASSED [100%] note");
    let unknown = format!("{SESSION}collected 8 items\n{bogus}===== 8 passed in 0.02s =====\n");
    let truncated = format!("{SESSION}collected 8 items\n{rows}");
    for original in [fenced, unknown, truncated] {
        let outcome = BuildLogCompressor.compress(&original, None);
        assert_eq!(outcome.output, original);
        assert!(outcome.operations.is_empty());
    }
}

#[test]
fn supports_selected_and_headerless_hosts_with_a_trailing_status() {
    let rows = run(FILE, 1..=12);
    for heading in [SESSION, ""] {
        let wrapped = format!(
            "$ python -m pytest -vv -k selected\n{heading}\
             collecting ... collected 16 items / 4 deselected / 12 selected\n\n{rows}======= 12 passed, 4 deselected in 0.02s =======\nShell exit code: 0"
        );
        for newline in ["\n", "\r\n"] {
            let input = wrapped.replace('\n', newline);
            let result =
                BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
            assert_eq!(result.operations, [BuildLogOperation::Reduction]);
            assert_eq!(oracle::decode(&result.output), input);
            assert!(result.output.ends_with("Shell exit code: 0"));
        }
    }
}

#[test]
fn mixed_line_endings_cannot_move_pass_looking_failure_text_into_scope() {
    let progress = run(FILE, 1..=12);
    let failure_rows = run(FILE, 51..=62);
    let tail = format!(
        "======== FAILURES ========\r\n{failure_rows}======= 1 failed, 12 passed in 0.02s ======="
    );
    let input = format!("{SESSION}collected 13 items / 1 error\n\n{progress}{tail}");
    let result = BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
    assert_eq!(result.operations, [BuildLogOperation::Reduction]);
    assert_eq!(result.output.matches(HEADER).count(), 1);
    assert!(result.output.ends_with(&tail));
    assert_eq!(oracle::decode(&result.output), input);
}

#[test]
fn counts_split_blocks_and_keeps_compacted_output_with_shell_recovery() {
    let rows: String = (1..=300)
        .map(|number| {
            format!(
                "{FILE}::test_reports_status[{number:03}] PASSED [{:3}%]\r\n",
                number * 100 / 300
            )
        })
        .collect();
    let input = format!(
        "{}collected 300 items\r\n\r\n{rows}======= 300 passed in 1.2s =======\r\n",
        SESSION.replace('\n', "\r\n")
    );
    let result = BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
    assert_eq!(result.output.matches(HEADER).count(), 2);
    assert!(result.output.contains("\"rows\":256}"));
    assert!(result.output.contains("\"rows\":44}"));
    assert_eq!(oracle::decode(&result.output), input);

    let store = InMemoryStore::new();
    let repeated = BuildLogCompressor.compress_with_recovery(
        &result.output,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(repeated.output, result.output);
    assert!(repeated.stash_writes.is_empty());
}

#[test]
fn leaves_a_single_pass_verbatim_when_the_header_costs_more() {
    let input = format!(
        "{SESSION}collected 1 item\n{}======= 1 passed in 0.02s =======",
        run(FILE, 1..=1)
    );
    let result = BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::None);
    assert_eq!(result.output, input);
    assert!(result.operations.is_empty());
}

#[test]
fn preserves_padded_counts_across_filtered_progress() {
    let rows: String = (1..=12)
        .map(|i| format!("{FILE}::test_case[{i}] PASSED   [{i:2}/12]\n"))
        .collect();
    let input = format!(
        "{SESSION}collected 16 items / 4 deselected / 12 selected\n\n{rows}\
         ===== 12 passed, 4 deselected in 0.02s =====\n"
    );
    for newline in ["\n", "\r\n"] {
        let raw = input.replace('\n', newline);
        let result = BuildLogCompressor.compress_with_recovery(&raw, None, &RecoveryMethod::None);
        assert_eq!(result.operations, [BuildLogOperation::Reduction]);
        assert!(result.output.contains("\"rows\":12}"));
        assert_eq!(oracle::decode(&result.output), raw);
    }
}

#[test]
fn respects_narrow_session_boundaries_and_keeps_diagnostics_literal() {
    let rows = run(FILE, 1..=12);
    let captured = run(OTHER_FILE, 1..=12);
    let tail = format!("= FAILURES =\n{captured}= 1 failed, 12 passed in 0.01s =");
    let input =
        format!("{SESSION}collected 13 items\n{rows}{FILE}::test_bad FAILED [100%]\n{tail}");
    let result = BuildLogCompressor.compress_with_options(
        &input,
        None,
        &RecoveryMethod::None,
        BuildLogMode::DiagnosticFailure,
    );
    assert_eq!(result.output.matches(HEADER).count(), 1);
    assert!(result.output.ends_with(&tail));
    assert_eq!(oracle::decode(&result.output), input);
}

#[test]
fn leaves_invalid_count_progress_verbatim() {
    for invalid in [
        "0/1", "1/0", "2/1", "1/12", "01/12", " 1/02", "1/x", "+1/12", "1/2/3",
    ] {
        let rows = format!("{FILE}::test_case PASSED [{invalid}]\n").repeat(12);
        let raw = format!("{SESSION}collected 12 items\n{rows}===== 12 passed in 0.01s =====\n");
        let result = BuildLogCompressor.compress_with_recovery(&raw, None, &RecoveryMethod::None);
        assert_eq!(result.output, raw, "{invalid}");
    }
}
