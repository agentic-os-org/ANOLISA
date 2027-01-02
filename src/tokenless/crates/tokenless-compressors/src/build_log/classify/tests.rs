use super::*;

#[test]
fn error_warning_and_failure_lines_are_diagnostic() {
    let templates = HashSet::new();
    for (format, line) in [
        (BuildLogFormat::Cargo, "error[E0308]: mismatched types"),
        (BuildLogFormat::Cargo, "warning: unused variable"),
        (BuildLogFormat::Npm, "npm ERR! code E404"),
        (BuildLogFormat::Go, "--- FAIL: TestThing (0.01s)"),
        (BuildLogFormat::Make, "Segmentation fault (core dumped)"),
    ] {
        assert_eq!(
            classify(line, format, &templates, BuildLogMode::Success),
            LineRole::Diagnostic,
            "line: {line}"
        );
    }
}

#[test]
fn dialects_assign_only_known_progress_to_routine_roles() {
    let templates = HashSet::new();
    for (format, line, family) in [
        (
            BuildLogFormat::Cargo,
            "Compiling serde v1.0.0",
            RoutineFamily::CargoCompile,
        ),
        (
            BuildLogFormat::Cargo,
            "test parser::accepts_valid_input ... ok",
            RoutineFamily::CargoTestPass,
        ),
        (
            BuildLogFormat::Pytest,
            "tests/test_a.py::case PASSED [10%]",
            RoutineFamily::PytestPass,
        ),
        (
            BuildLogFormat::Pytest,
            "tests/test_a.py ........ [ 40%]",
            RoutineFamily::PytestProgress,
        ),
        (
            BuildLogFormat::Npm,
            "npm http fetch GET 200 https://registry/npm 20ms",
            RoutineFamily::NpmFetch,
        ),
        (
            BuildLogFormat::Jest,
            "PASS src/a.test.js",
            RoutineFamily::JestPass,
        ),
        (
            BuildLogFormat::Go,
            "go: downloading example.com/mod v1.0.0",
            RoutineFamily::GoDownload,
        ),
        (
            BuildLogFormat::Make,
            "cc -O2 -c src/a.c -o build/a.o",
            RoutineFamily::MakeCompile,
        ),
    ] {
        assert_eq!(
            classify(line, format, &templates, BuildLogMode::Success),
            LineRole::Routine(family)
        );
    }
    assert_eq!(
        classify(
            "unrecognized but potentially important output",
            BuildLogFormat::Cargo,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Unknown
    );
}

#[test]
fn pytest_verbose_skip_is_not_routine_progress() {
    assert_eq!(
        classify(
            "tests/test_a.py::case SKIPPED [ 50%]",
            BuildLogFormat::Pytest,
            &HashSet::new(),
            BuildLogMode::Success,
        ),
        LineRole::Unknown
    );
}

#[test]
fn pytest_skip_reason_containing_passed_is_not_a_passing_test() {
    assert_eq!(
        classify(
            "tests/test_mod.py::test_00 SKIPPED (requires PASSED status) [  3%]",
            BuildLogFormat::Pytest,
            &HashSet::new(),
            BuildLogMode::Success,
        ),
        LineRole::Unknown
    );
}

#[test]
fn pytest_parameterized_node_id_with_spaces_still_counts_as_passed() {
    for line in [
        "tests/test_mod.py::test_example[case 0] PASSED [  3%]",
        "tests/test_mod.py::test_example[case 0] PASSED  [  3%]",
        "tests/test_mod.py::test_example[✓] PASSED [  3%]",
        "tests/test_mod.py::test_example[opening bracket [ case 0] PASSED  [  3%]",
        "tests/test_mod.py::test_example[closing ] case 0] PASSED [  3%]",
        "tests/test_mod.py::test_example[opening [ case 0] PASSED",
    ] {
        assert_eq!(
            classify(
                line,
                BuildLogFormat::Pytest,
                &HashSet::new(),
                BuildLogMode::Success,
            ),
            LineRole::Routine(RoutineFamily::PytestPass),
            "line: {line}"
        );
    }
}

#[test]
fn pytest_count_progress_suffix_still_classifies_outcomes() {
    let templates = HashSet::new();
    for line in [
        "tests/test_mod.py::test_example[0] PASSED      [ 1/30]",
        "tests/test_mod.py::test_example[0] PASSED [30/30]",
        "tests/test_mod.py::test_example[0] PASSED",
    ] {
        assert_eq!(
            classify(
                line,
                BuildLogFormat::Pytest,
                &templates,
                BuildLogMode::Success,
            ),
            LineRole::Routine(RoutineFamily::PytestPass),
            "line: {line}"
        );
    }
    assert_eq!(
        classify(
            "tests/test_mod.py ........ [ 1/30]",
            BuildLogFormat::Pytest,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Routine(RoutineFamily::PytestProgress),
    );
    assert_eq!(
        classify(
            "tests/test_mod.py::test_example[0] SKIPPED (requires PASSED status) [ 2/30]",
            BuildLogFormat::Pytest,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Unknown,
    );
    assert_eq!(
        classify(
            "tests/test_mod.py::test_example[0] FAILED [ 3/30]",
            BuildLogFormat::Pytest,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Diagnostic,
    );
    for line in [
        "tests/test_mod.py::test_example[0] PASSED [ 0/0]",
        "tests/test_mod.py::test_example[0] PASSED [31/30]",
        "tests/test_mod.py::test_example[0] PASSED [1/x]",
        "tests/test_mod.py::test_example[0] PASSED [1/30",
    ] {
        assert_eq!(
            classify(
                line,
                BuildLogFormat::Pytest,
                &templates,
                BuildLogMode::Success,
            ),
            LineRole::Unknown,
            "line: {line}"
        );
    }
}

#[test]
fn pytest_outcome_scanner_fails_open_for_unknown_and_short_tails() {
    let templates = HashSet::new();
    for line in [
        "foo::bar",
        "foo::bar P",
        "foo::bar PAS",
        "foo::bar UNKNOWN",
        "foo::bar[case PASSED here] [ 3%]",
        "foo::bar[case PASSED (text)] SKIPPED (requires PASSED status) [  3%]",
        "foo::bar[literal ] PASSED (text)] SKIPPED [  3%]",
        "foo::bar[case PASSED [fake]] [  3%]",
        "foo::bar PASSED [unrecognized]",
        "foo::bar[case PASSED",
        "foo::bar 未知",
    ] {
        assert_eq!(
            classify(
                line,
                BuildLogFormat::Pytest,
                &templates,
                BuildLogMode::Success,
            ),
            LineRole::Unknown,
            "line: {line}"
        );
    }
}

#[test]
fn pytest_nonstandard_outcomes_remain_diagnostic() {
    let templates = HashSet::new();
    for line in [
        "tests/test_a.py::case XPASS [25%]",
        "tests/test_a.py::case XFAIL [50%]",
        "XPASS tests/test_a.py::case - behavior changed",
        "XFAIL tests/test_a.py::case - expected failure",
    ] {
        assert_eq!(
            classify(
                line,
                BuildLogFormat::Pytest,
                &templates,
                BuildLogMode::Success
            ),
            LineRole::Diagnostic,
            "line: {line}"
        );
    }
}

#[test]
fn pytest_quiet_summary_is_strong_dialect_evidence() {
    assert_eq!(
        format_evidence(BuildLogFormat::Pytest, "38 passed in 1.23s"),
        Evidence { strong: 1, weak: 0 }
    );
    assert_eq!(
        format_evidence(BuildLogFormat::Pytest, "1 failed, 33 passed in 2.14s"),
        Evidence { strong: 1, weak: 0 }
    );
}

#[test]
fn npm_warnings_and_make_directories_are_preserved() {
    let templates = HashSet::new();
    assert_eq!(
        classify(
            "npm WARN deprecated old-package@1.0.0",
            BuildLogFormat::Npm,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Diagnostic
    );
    for line in [
        "make[1]: Entering directory '/work/lib'",
        "make[1]: Leaving directory '/work/lib'",
    ] {
        assert_eq!(
            classify(
                line,
                BuildLogFormat::Make,
                &templates,
                BuildLogMode::Success
            ),
            LineRole::Phase
        );
    }
}

#[test]
fn summaries_and_phase_boundaries_are_not_routine() {
    let templates = HashSet::new();
    assert_eq!(
        classify(
            "Finished `release` profile [optimized] target(s) in 1s",
            BuildLogFormat::Cargo,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Summary
    );
    assert_eq!(
        classify(
            "===== test session starts =====",
            BuildLogFormat::Pytest,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Phase
    );
}

#[test]
fn package_names_containing_error_are_not_diagnostics() {
    let templates = HashSet::new();
    assert_eq!(
        classify(
            "npm http fetch GET 200 https://registry/npm/http-errors 20ms",
            BuildLogFormat::Npm,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Routine(RoutineFamily::NpmFetch)
    );
    assert_eq!(
        classify(
            "Compiling error-chain v0.12.4",
            BuildLogFormat::Cargo,
            &templates,
            BuildLogMode::Success,
        ),
        LineRole::Routine(RoutineFamily::CargoCompile)
    );
}

#[test]
fn generic_requires_a_preselected_dominant_template() {
    let line = "progress: item 42 complete";
    let template = generic_progress_template(line).unwrap();
    assert_eq!(
        classify(
            line,
            BuildLogFormat::Generic,
            &HashSet::new(),
            BuildLogMode::Success,
        ),
        LineRole::Unknown
    );
    assert_eq!(
        classify(
            line,
            BuildLogFormat::Generic,
            &HashSet::from([template.clone()]),
            BuildLogMode::Success,
        ),
        LineRole::Routine(RoutineFamily::Generic)
    );
    assert_eq!(
        classify(
            line,
            BuildLogFormat::Generic,
            &HashSet::from([template]),
            BuildLogMode::DiagnosticFailure,
        ),
        LineRole::Unknown
    );
}

#[test]
fn diagnostic_failure_mode_locks_failure_anchors_while_preserving_go_pass() {
    let templates = HashSet::new();
    assert!(matches!(
        classify(
            "--- PASS: TestHealthy (0.00s)",
            BuildLogFormat::Go,
            &templates,
            BuildLogMode::DiagnosticFailure,
        ),
        LineRole::Routine(_)
    ));
    for (format, line) in [
        (BuildLogFormat::Cargo, "assertion `left == right` failed"),
        (BuildLogFormat::Cargo, "   |     ^^^^^^ expected `u32`"),
        (BuildLogFormat::Pytest, "E       AssertionError: expected 1"),
        (BuildLogFormat::Generic, "--- failing block marker"),
    ] {
        assert_eq!(
            classify(line, format, &templates, BuildLogMode::DiagnosticFailure),
            LineRole::Diagnostic,
            "line: {line}"
        );
    }
}

#[test]
fn failure_mode_anchors_do_not_promote_midline_substrings_in_routine_lines() {
    let templates = HashSet::new();
    for (format, line) in [
        (BuildLogFormat::Cargo, "   Compiling crate-left:info v0.1.0"),
        (
            BuildLogFormat::Cargo,
            "test suite::checks_Expected:_Actual:_right:_FAILED: ... ok",
        ),
        (
            BuildLogFormat::Cargo,
            "Compiling BUILD_FAILED_handler v0.1.0",
        ),
    ] {
        assert!(
            matches!(
                classify(line, format, &templates, BuildLogMode::DiagnosticFailure),
                LineRole::Routine(_)
            ),
            "expected routine line for `{line}`"
        );
    }
    for (format, line) in [
        (BuildLogFormat::Cargo, "  left: 1"),
        (BuildLogFormat::Cargo, " right: 2"),
        (BuildLogFormat::Jest, "  Expected: 401"),
        (BuildLogFormat::Jest, "  Actual: 200"),
        (BuildLogFormat::Generic, "FAILED: build.o"),
    ] {
        assert_eq!(
            classify(line, format, &templates, BuildLogMode::DiagnosticFailure),
            LineRole::Diagnostic,
            "expected diagnostic anchor for `{line}`"
        );
    }
}

#[test]
fn npm_http_fetch_checks_status_field_not_arbitrary_tokens() {
    let templates = HashSet::new();
    for mode in [BuildLogMode::Success, BuildLogMode::DiagnosticFailure] {
        for line in [
            "npm http fetch GET 200 https://registry.npmjs.org/accepts 23ms",
            "npm http fetch POST 201 https://registry.npmjs.org/pkg 45ms (cache hit)",
            "npm http fetch HEAD 204 https://registry.npmjs.org/pkg 12ms",
        ] {
            assert_eq!(
                classify(line, BuildLogFormat::Npm, &templates, mode),
                LineRole::Routine(RoutineFamily::NpmFetch),
                "expected routine fetch for `{line}` in {mode:?}"
            );
        }
        for line in [
            "npm http fetch GET 404 https://registry.npmjs.org/missing 200 ms",
            "npm http fetch GET 503 https://registry.npmjs.org/pkg 204 ms",
            "npm http fetch GET 500 https://registry.npmjs.org/pkg/200 15ms",
            "npm http fetch GET 403 https://registry.npmjs.org/pkg 200",
            "npm http fetch 404 https://registry.npmjs.org/pkg 200 ms",
            "npm http fetch get 200 https://registry.npmjs.org/pkg 20ms",
            "npm http fetch GET 2001 https://registry.npmjs.org/pkg 200 ms",
        ] {
            assert_eq!(
                classify(line, BuildLogFormat::Npm, &templates, mode),
                LineRole::Unknown,
                "expected failing or malformed fetch to stay unknown for `{line}` in {mode:?}"
            );
        }
    }
}
