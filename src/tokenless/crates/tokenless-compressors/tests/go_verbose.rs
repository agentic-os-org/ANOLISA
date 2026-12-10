//! Public API tests for the Go test output layout.

use std::{fmt::Write as _, path::PathBuf};

use tokenless_ccr::{InMemoryStore, RecoveryMethod, StashStore};
use tokenless_compressors::{BuildLogCompressor, BuildLogMode, Recoverability};

mod common;
use common::{
    build_log_harness as harness,
    go_verbose_oracle::{HEADER, decode},
    literal_oracle::strip_sgr,
};

fn fixtures_dir() -> PathBuf {
    PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("tests/fixtures/build_logs/go_verbose")
}

fn passing_rows(prefix: &str, count: usize) -> String {
    let mut output = String::new();
    for index in 0..count {
        writeln!(output, "=== RUN   Test{prefix}{index:03}").unwrap();
        writeln!(output, "--- PASS: Test{prefix}{index:03} (0.00s)").unwrap();
    }
    output
}

fn successful_package(body: &str) -> String {
    format!("{body}PASS\nok  \texample.test/demo\t0.010s\n")
}

fn check(input: &str, expect_compacted: bool) -> String {
    harness::check_lossless(input, HEADER, expect_compacted, strip_sgr, decode)
}

fn decode_with_shell_recovery(output: &str, store: &InMemoryStore) -> String {
    let mut restored = String::new();
    for line in output.split_inclusive('\n') {
        if let Some((_, key)) = line.split_once("If needed, run in shell: tokenless retrieve ") {
            let key = key.strip_suffix('\n').unwrap();
            restored.push_str(&store.retrieve(key).unwrap().unwrap());
        } else {
            restored.push_str(line);
        }
    }
    decode(&restored)
}

#[test]
fn provenance_matches_all_committed_fixtures() {
    harness::verify_provenance_digests(&fixtures_dir(), 3);
}

#[test]
fn captured_go_output_round_trips_and_matches_goldens() {
    let dir = fixtures_dir();
    for (name, mode) in [
        ("encoding_json", BuildLogMode::Success),
        ("archive_zip", BuildLogMode::Success),
        ("serial_failure", BuildLogMode::DiagnosticFailure),
    ] {
        let raw = std::fs::read_to_string(dir.join(format!("{name}.txt"))).unwrap();
        let golden = std::fs::read_to_string(dir.join(format!("{name}.expected.txt"))).unwrap();
        assert!(BuildLogCompressor::detect(&raw), "{name}");
        assert_eq!(
            harness::check_lossless_with_recovery(
                &raw,
                HEADER,
                true,
                strip_sgr,
                decode,
                &RecoveryMethod::None,
            ),
            golden,
            "{name}"
        );

        let without_stash =
            BuildLogCompressor.compress_with_options(&raw, None, &RecoveryMethod::None, mode);
        assert_eq!(without_stash.output, golden, "{name}");
        assert_eq!(without_stash.recoverability, Recoverability::Lossless);
        assert!(without_stash.stash_writes.is_empty());
        if mode == BuildLogMode::DiagnosticFailure {
            assert!(
                without_stash
                    .output
                    .contains("intentional fixture failure: expected three records, got two")
            );
        }
    }
}

#[test]
fn real_nested_passes_can_be_retrieved_alongside_the_lossless_layout() {
    let raw = std::fs::read_to_string(fixtures_dir().join("encoding_json.txt")).unwrap();
    let store = InMemoryStore::new();
    let recovery = RecoveryMethod::Shell;
    let result = BuildLogCompressor.compress_with_recovery(&raw, Some(&store), &recovery);
    assert_eq!(result.recoverability, Recoverability::Retrievable);
    assert!(result.output.contains(HEADER));
    assert!(!result.stash_writes.is_empty());
    assert_eq!(decode_with_shell_recovery(&result.output, &store), raw);
}

#[test]
fn retains_a_literal_row_after_the_declared_block() {
    let input = successful_package(&format!(
        "$ go test -v .\n{}TestLiteral\t0.00\n",
        passing_rows("Serial", 24)
    ));
    let output = check(&input, true);
    assert!(output.contains(&format!("{HEADER}24 rows\n")));
    assert!(output.contains("\nTestLiteral\t0.00\nPASS\n"));
}

#[test]
fn leaves_literal_headers_with_nonstandard_endings_alone() {
    let passes = passing_rows("Serial", 24);
    for ending in ["\n", "\r\n", "\t\n"] {
        let literal = format!("{HEADER}1 rows{ending}TestPrior\t0.00\n");
        let input = successful_package(&format!("{passes}{literal}"));
        for recovery in [RecoveryMethod::None, RecoveryMethod::Shell] {
            let store = InMemoryStore::new();
            let result = BuildLogCompressor.compress_with_recovery(&input, Some(&store), &recovery);
            assert!(result.operations.is_empty(), "header ending {ending:?}");
            assert!(result.stash_writes.is_empty());
            assert_eq!(store.len(), 0);
            assert_eq!(result.output, input);
        }
    }
}

#[test]
fn preserves_nested_parallel_failed_and_fenced_records() {
    let nested_and_parallel = concat!(
        "=== RUN   TestParent\n",
        "=== RUN   TestParent/child\n",
        "--- PASS: TestParent (0.01s)\n",
        "    --- PASS: TestParent/child (0.01s)\n",
        "=== RUN   TestParallel\n",
        "=== PAUSE TestParallel\n",
        "=== CONT  TestParallel\n",
        "--- PASS: TestParallel (0.01s)\n",
    );
    let failure = concat!(
        "=== RUN   TestBroken\n",
        "    demo_test.go:42: expected three records, got two\n",
        "--- FAIL: TestBroken (0.02s)\n",
    );
    let fenced = format!(
        "```text\n{HEADER}1 rows\nTestLiteral\t0.00\n{}```\n",
        passing_rows("Fenced", 8)
    );
    let input = format!(
        "{}{nested_and_parallel}{failure}{fenced}FAIL\nFAIL\texample.test/demo\t0.031s\nFAIL\n",
        passing_rows("Serial", 24),
    );
    let result = BuildLogCompressor.compress_with_options(
        &input,
        None,
        &RecoveryMethod::Shell,
        BuildLogMode::DiagnosticFailure,
    );
    assert!(result.output.contains(&format!("{HEADER}24 rows\n")));
    assert!(result.output.contains(nested_and_parallel));
    assert!(result.output.contains(failure));
    assert!(result.output.contains(&fenced));
    assert_eq!(decode(&result.output), input);
    assert!(result.stash_writes.is_empty());
}

#[test]
fn keeps_uncertified_and_mismatched_records_unchanged() {
    let pairs = passing_rows("Serial", 24);
    let log = successful_package(&pairs);
    for input in [
        pairs,
        log.replace("--- PASS: TestSerial", "--- PASS: TestDifferent"),
        log.replace('\n', "\r\n"),
        format!("Some documentation\n```text\n{log}```\n"),
        successful_package("=== RUN   TestShort\n--- PASS: TestShort (0.00s)\n"),
    ] {
        assert_eq!(check(&input, false), input);
    }
}

#[test]
fn compacts_unicode_go_identifiers_without_relaxing_record_boundaries() {
    let names = passing_rows("更新_٣", 16) + &passing_rows("Κατάλογος", 8);
    let log = successful_package(&names);
    let output = check(&log, true);
    assert!(output.contains(&format!("{HEADER}24 rows\n")));
    assert!(output.contains("Test更新_٣000\t0.00\n"));
    assert!(output.contains("TestΚατάλογος007\t0.00\n"));

    // Go admits letters and decimal digits, not every Unicode number.
    for suffix in ["²", "Ⅳ", "e\u{301}", "😀", "/子例", "\t子例"] {
        let literal = passing_rows(suffix, 12);
        let log = successful_package(&format!("{names}{literal}"));
        assert!(check(&log, true).contains(&literal), "{suffix:?}");
    }
}

#[test]
fn recognizes_package_heads_without_consuming_them() {
    let log = successful_package(&passing_rows("Serial", 24));
    for head in [
        "?   \texample.test/other\t[no test files]\n",
        "# example.test/other\n",
    ] {
        let input = format!("{head}{log}");
        let output = check(&input, true);
        assert!(output.starts_with(head));
    }
    let prose = format!("# heading for a documentation excerpt\n{log}");
    assert_eq!(check(&prose, false), prose);
}

#[test]
fn skips_complete_filtered_packages_but_preserves_their_output() {
    let warning = "testing: warning: no tests to run\nPASS\n";
    let empty = format!("{warning}ok  \texample.org/db\t0.007s [no tests to run]\n");
    let cached = format!("{warning}ok  \texample.org/db\t(cached) [no tests to run]\n");
    let coverage = "coverage: 0.0% of statements in ./...";
    let covered = format!(
        "{warning}{coverage}\nok  \texample.org/db\t0.008s\t{coverage} [no tests to run]\n"
    );
    let no_tests = "\texample.org/api\t\tcoverage: 0.0% of statements\n";
    let body = successful_package(&passing_rows("Selected", 24));
    for head in [
        empty.clone(),
        format!("$ go test -v -run Selected ./...\n{empty}{cached}"),
        format!("{no_tests}{covered}"),
        no_tests.to_owned(),
    ] {
        let input = format!("{head}{body}");
        let output = check(&input, true);
        assert!(output.starts_with(&format!("{head}{HEADER}24 rows\n")));
    }
}

#[test]
fn keeps_shuffle_seeds_without_using_them_as_package_results() {
    let pairs = passing_rows("Shuffled", 24);
    let body = successful_package(&pairs);
    for seed in [0, 42, -17, i64::MIN, i64::MAX] {
        let marker = format!("-test.shuffle {seed}\n");
        let filtered = format!(
            "{marker}testing: warning: no tests to run\nPASS\n\
             ok  \texample.org/db\t0.005s [no tests to run]\n{marker}"
        );
        for head in [&marker, &filtered] {
            let output = check(&format!("{head}{body}"), true);
            assert!(output.starts_with(&format!("{head}{HEADER}24 rows\n")));
            let partial = format!("{head}{pairs}");
            assert_eq!(check(&partial, false), partial);
        }
    }
}

#[test]
fn rejects_lookalikes_of_the_printed_shuffle_seed() {
    let body = successful_package(&passing_rows("Shuffled", 24));
    for seed in [
        "",
        "on",
        "off",
        "+42",
        "04",
        "-0",
        " 42",
        "42x",
        "9223372036854775808",
    ] {
        let input = format!("-test.shuffle {seed}\n{body}");
        assert_eq!(check(&input, false), input);
    }
}

#[test]
fn recognizes_filtered_packages_even_when_initializers_ran() {
    let pairs = passing_rows("Selected", 24);
    let body = successful_package(&pairs);
    for report in [
        "[no statements]",
        "1.7% of statements",
        "33.3% of statements in ./...",
        "50.0% of statements",
        "100.0% of statements",
    ] {
        let head = format!(
            "testing: warning: no tests to run\nPASS\ncoverage: {report}\n\
             ok  \texample.org/db\t(cached)\tcoverage: {report} [no tests to run]\n"
        );
        let output = check(&format!("{head}{body}"), true);
        assert!(output.starts_with(&format!("{head}{HEADER}24 rows\n")));
        let partial = format!("{head}{pairs}");
        assert_eq!(check(&partial, false), partial);
    }
}

#[test]
fn rejects_invalid_or_inconsistent_filtered_coverage() {
    let body = successful_package(&passing_rows("Selected", 24));
    for report in [
        "100.1% of statements",
        "101.0% of statements",
        "01.0% of statements",
        "1% of statements",
        "9.99% of statements",
        "0.0% of statements in ",
        "[no statements] extra",
        "50.0% of statements in ./...\t",
    ] {
        let input = format!(
            "testing: warning: no tests to run\nPASS\ncoverage: {report}\n\
             ok  \texample.org/db\t0.007s\tcoverage: {report} [no tests to run]\n{body}"
        );
        assert_eq!(check(&input, false), input);
    }
    let mismatch = format!(
        "testing: warning: no tests to run\nPASS\ncoverage: 50.0% of statements\n\
         ok  \texample.org/db\t0.007s\tcoverage: 0.0% of statements [no tests to run]\n{body}"
    );
    assert_eq!(check(&mismatch, false), mismatch);
}

#[test]
fn filtered_summary_cannot_certify_later_truncated_tests() {
    let warning = "testing: warning: no tests to run\nPASS\n";
    let summary = "ok  \texample.org/db\t0.007s [no tests to run]\n";
    let pairs = passing_rows("Selected", 24);
    let coverage = "coverage: 0.0% of statements";
    let covered = format!("{coverage}\nok  \tm/db\t0.007s\t{coverage} [no tests to run]\n");
    for head in [summary, &covered] {
        let partial = format!("{warning}{head}{pairs}");
        assert_eq!(check(&partial, false), partial);
    }

    let log = successful_package(&pairs);
    for head in [
        warning.to_owned(),
        format!("{warning}ok  \texample.org/db\t0.007s\n"),
        format!("{warning}{}", summary.replace("0.007s", "later")),
        format!("{warning}{}", summary.replace("ok  ", "FAIL")),
        format!("{warning}coverage: 0.0% of statements\n{summary}"),
        format!("{warning}{summary}").replace('\n', "\r\n"),
        format!("{warning}{summary}unrelated output\n"),
    ] {
        let input = format!("{head}{log}");
        assert_eq!(check(&input, false), input);
    }
}

#[test]
fn splits_long_runs_at_the_row_limit() {
    let log = successful_package(&passing_rows("Serial", 600));
    let output = check(&log, true);
    let row_counts = output
        .lines()
        .filter_map(|line| line.strip_prefix(HEADER))
        .collect::<Vec<_>>();
    assert_eq!(row_counts, ["256 rows", "256 rows", "88 rows"]);
}

#[test]
fn preserves_examples_duplicate_names_and_partial_tail() {
    let cycle = format!(
        "{}=== RUN   ExampleResult\n--- PASS: ExampleResult (0.00s)\n",
        passing_rows("Repeat", 16)
    );
    let log = successful_package(&cycle.repeat(2));
    let output = check(log.trim_end_matches('\n'), true);
    assert_eq!(output.matches("\nExampleResult\t0.00\n").count(), 2);
    assert!(!output.ends_with('\n'));
}

#[test]
fn keeps_pairs_with_other_output_or_unhandled_timings_verbatim() {
    let ordinary = passing_rows("Serial", 20);
    for pair in [
        "=== RUN   TestLogged\n    sample_test.go:13: an example message\n--- PASS: TestLogged (0.01s)\n",
        "=== RUN   TestSlow\n--- PASS: TestSlow (1m05s)\n",
        "=== RUN   TestTrailing\n--- PASS: TestTrailing (0.01s) \t\n",
        "=== RUN   TestSignal\n--- PASS: TestSignal (0.01s)\x07\n",
    ] {
        let log = successful_package(&format!("{ordinary}{pair}{ordinary}"));
        let output = check(&log, true);
        assert!(output.contains(pair));
        assert_eq!(output.matches(HEADER).count(), 2);
    }
}

#[test]
fn retrieval_for_go_downloads_does_not_overlap_pass_blocks() {
    let mut input = successful_package(&passing_rows("First", 24));
    let mut downloads = String::new();
    for index in 0..40 {
        writeln!(
            downloads,
            "go: downloading example.test/dependency{index} v1.7.2"
        )
        .unwrap();
    }
    input.push_str(&downloads);
    input.push_str(&successful_package(&passing_rows("Second", 24)));
    let store = InMemoryStore::new();
    let recovery = RecoveryMethod::Shell;
    let result = BuildLogCompressor.compress_with_recovery(&input, Some(&store), &recovery);
    assert_eq!(result.recoverability, Recoverability::Retrievable);
    assert_eq!(result.output.matches(HEADER).count(), 2);
    assert_eq!(result.stash_writes.len(), 1);
    assert_eq!(store.len(), 1);
    let hash = &result.stash_writes[0].key;
    let payload = store.retrieve(hash).unwrap().unwrap();
    assert!(downloads.contains(&payload));
    assert_eq!(result.output.matches(hash).count(), 1);
    assert_eq!(decode_with_shell_recovery(&result.output, &store), input);
    let again = BuildLogCompressor.compress_with_recovery(&result.output, Some(&store), &recovery);
    assert_eq!(again.output, result.output);
    assert!(again.stash_writes.is_empty());
}
