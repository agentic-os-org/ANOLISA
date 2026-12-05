use super::super::*;

use std::sync::atomic::{AtomicUsize, Ordering};

use tokenless_ccr::{InMemoryStore, StashError, recovery_hashes};

struct RecordingStore {
    inner: InMemoryStore,
    calls: AtomicUsize,
    fail_after: Option<usize>,
}

impl RecordingStore {
    fn new(fail_after: Option<usize>) -> Self {
        Self {
            inner: InMemoryStore::new(),
            calls: AtomicUsize::new(0),
            fail_after,
        }
    }

    fn calls(&self) -> usize {
        self.calls.load(Ordering::Relaxed)
    }
}

impl StashStore for RecordingStore {
    fn stash(&self, payload: &str) -> Result<StashWrite, StashError> {
        let call = self.calls.fetch_add(1, Ordering::Relaxed);
        if self.fail_after.is_some_and(|limit| call >= limit) {
            return Err(StashError::Backend(
                "simulated vitest stash failure".to_owned(),
            ));
        }
        self.inner.stash(payload)
    }

    fn retrieve(&self, key: &str) -> Result<Option<String>, StashError> {
        self.inner.retrieve(key)
    }

    fn len(&self) -> usize {
        self.inner.len()
    }

    fn evict_expired(&self) -> Result<usize, StashError> {
        self.inner.evict_expired()
    }

    fn delete(&self, key: &str, generation: u64) -> Result<bool, StashError> {
        self.inner.delete(key, generation)
    }
}

fn passing_spec_run(start: usize, count: usize) -> String {
    let mut out = String::new();
    for idx in start..start + count {
        match idx % 9 {
            0 => out.push_str(&format!(
                " ✓ src/error/handler_{idx:02}.test.ts (8 tests) {}ms\n",
                12 + (idx % 40)
            )),
            4 => out.push_str(&format!(
                " ✓ |unit| packages/core/src/module_{idx:02}.spec.ts (14 tests | 1 skipped) {}ms\n",
                25 + (idx % 60)
            )),
            7 => out.push_str(&format!(
                " ↓ packages/legacy/src/compat_{idx:02}.test.ts (3 tests | 3 skipped)\n"
            )),
            _ => out.push_str(&format!(
                " ✓ packages/app/src/feature_{idx:02}.test.ts ({} tests) {}ms\n",
                4 + (idx % 12),
                10 + (idx % 95)
            )),
        }
    }
    out
}

fn passing_vitest_log(spec_count: usize) -> String {
    let mut out = String::from(" RUN  v3.2.4 /workspace/app\n\n");
    out.push_str(&passing_spec_run(1, spec_count));
    out.push_str(&format!(
        "\n Test Files  {spec_count} passed ({spec_count})\n      Tests  {} passed ({})\n   Start at  10:14:22\n   Duration  2.14s (transform 280ms, setup 0ms, collect 980ms, tests 760ms, environment 0ms, prepare 340ms)\n",
        spec_count * 8,
        spec_count * 8,
    ));
    out
}

fn mixed_pass_fail_vitest_log() -> String {
    let mut out = String::from(concat!(
        "$ pnpm test\n",
        "> app@1.0.0 test /workspace/app\n",
        "> vitest run\n",
        "\n",
        " RUN  v3.2.4 /workspace/app\n",
        "\n",
    ));
    out.push_str(&passing_spec_run(1, 20));
    out.push_str(concat!(
        "stderr | src/auth/session.test.ts > session > rejects expired token\n",
        "Warning: token clock skew exceeded tolerance (42ms)\n",
        "✓ synthetic console line inside stderr (1 test) 1ms\n",
        "\n",
        "stdout | src/auth/session.test.ts > session > rejects expired token\n",
        "debug: issuing retry verification request\n",
        "\n",
        " ❯ src/auth/session.test.ts (5 tests | 1 failed) 34ms\n",
        "   ✓ session > accepts valid token 4ms\n",
        "   × session > rejects expired token 18ms\n",
        "     → expected 200 to be 401 // Object.is equality\n",
        "   ✓ session > refreshes session 3ms\n",
        "   ✓ session > revokes session 2ms\n",
        "   ✓ session > rotates signing key 2ms\n",
    ));
    out.push_str(&passing_spec_run(21, 20));
    out.push_str(concat!(
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n",
        "\n",
        " FAIL  src/auth/session.test.ts > session > rejects expired token\n",
        "AssertionError: expected 200 to be 401 // Object.is equality\n",
        "\n",
        "- Expected\n",
        "+ Received\n",
        "\n",
        "- 401\n",
        "+ 200\n",
        "✓ diff snippet line that must remain verbatim (2 tests) 1ms\n",
        "\n",
        " ❯ src/auth/session.test.ts:42:21\n",
        "     40|   const res = await verify(expiredToken)\n",
        "     41|   expect(res.status).toBe(401)\n",
        "     42|                     ^\n",
        "     43| })\n",
        "    at verifyToken (src/auth/verify.ts:18:11)\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n",
        "\n",
        " Test Files  1 failed | 40 passed (41)\n",
        "      Tests  1 failed | 324 passed (325)\n",
        "   Start at  10:14:22\n",
        "   Duration  2.41s (transform 310ms, setup 0ms, collect 1.12s, tests 845ms, environment 0ms, prepare 420ms)\n",
        "  Transform  310ms\n",
    ));
    out
}

fn expand_markers(
    outcome: &BuildLogOutcome,
    store: &dyn StashStore,
    method: &RecoveryMethod,
) -> String {
    let mut restored = String::new();
    let mut references = 0;
    for line in outcome.output.split_inclusive('\n') {
        let hashes = recovery_hashes(line, method);
        if hashes.is_empty() {
            restored.push_str(line);
            continue;
        }
        assert_eq!(hashes.len(), 1);
        references += 1;
        let payload = store.retrieve(hashes[0]).unwrap().unwrap();
        assert_eq!(compute_key(payload.as_bytes()), hashes[0]);
        assert!(
            outcome
                .stash_writes
                .iter()
                .any(|write| write.key == hashes[0])
        );
        restored.push_str(&payload);
    }
    assert_eq!(references, outcome.metrics.omitted_blocks);
    restored
}

#[test]
fn detects_vitest_variants_and_routes_to_vitest_stage1() {
    let bannerless = format!(
        "{} Test Files  12 passed (12)\n      Tests  96 passed (96)\n",
        passing_spec_run(1, 12)
    );
    let browser_tagged = "\
         RUN  v4.0.0-beta.1 /workspace/ui\n\
         ✓ [chromium] src/button.test.tsx (5 tests) 310ms\n\
         ✓ [chromium] src/modal.test.tsx (4 tests | 1 todo) 220ms\n\
         Test Files  2 passed (2)\n\
              Tests  9 passed (9)\n";
    let failure_only = "\
         RUN  v2.1.8 /workspace/api\n\
         ❯ src/broken.test.ts (2 tests | 1 failed) 15ms\n\
        ⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯\n\
         Test Files  1 failed (1)\n";

    for sample in [
        passing_vitest_log(12),
        mixed_pass_fail_vitest_log(),
        bannerless,
        browser_tagged.to_owned(),
        failure_only.to_owned(),
    ] {
        assert!(BuildLogCompressor::detect(&sample), "undetected:\n{sample}");
        assert!(
            matches!(
                detect_log(&sample).route,
                Some(DetectedRoute::Stage1(Stage1Selection::Vitest))
            ),
            "expected Vitest route, got {:?} for:\n{sample}",
            detect_log(&sample).route
        );
    }
}

#[test]
fn rejects_jest_pytest_generic_fenced_and_isolated_markers() {
    let jest = "\
        PASS src/math.test.ts\n\
          math\n\
            ✓ adds numbers (3 ms)\n\
            ✓ subtracts numbers (1 ms)\n\
            ✓ multiplies numbers (2 ms)\n\
        Test Suites: 1 passed, 1 total\n\
        Tests:       3 passed, 3 total\n\
        Snapshots:   0 total\n\
        Time:        1.234 s\n";
    assert!(matches!(
        detect_log(jest).route,
        Some(DetectedRoute::Scored(BuildLogFormat::Jest))
    ));

    let pytest = "\
        === test session starts ===\n\
        tests/test_a.py::test_one PASSED\n\
        tests/test_a.py::test_two PASSED\n\
        === 2 passed in 0.12s ===\n";
    assert!(matches!(
        detect_log(pytest).route,
        Some(DetectedRoute::Scored(BuildLogFormat::Pytest))
    ));

    let vitest_log = passing_vitest_log(12);
    for non_vitest in [
        format!("# Vitest example\n```text\n{vitest_log}```\n"),
        format!("~~~text\n{vitest_log}~~~\n"),
        format!("Vitest output example:\n{vitest_log}"),
        " RUN  v3.2.4 /workspace/app\n".to_owned(),
        " Test Files  4 passed (4)\n".to_owned(),
        " ✓ src/only_one.test.ts (4 tests) 12ms\n".to_owned(),
        " ✓ src/broken.test.ts (5 tests | 1 failed) 12ms\n".to_owned(),
        "plain text with ✓ checkmarks and no vitest structure\n".repeat(12),
    ] {
        assert!(
            !BuildLogCompressor::detect(&non_vitest),
            "should not detect:\n{non_vitest}"
        );
    }
}

#[test]
fn compacts_passing_45_spec_run_with_exact_stash_roundtrip_and_token_savings() {
    let input = passing_vitest_log(45);
    let before_tokens = estimate_tokens(&input);
    assert!(before_tokens >= 400);

    for method in [
        RecoveryMethod::Shell,
        RecoveryMethod::tool("vitest_retrieve").unwrap(),
    ] {
        let store = RecordingStore::new(None);
        let outcome = BuildLogCompressor.compress_with_recovery(&input, Some(&store), &method);
        assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
        assert_eq!(outcome.recoverability, crate::Recoverability::Retrievable);
        assert_eq!(outcome.metrics.omitted_blocks, 1);
        assert_eq!(outcome.metrics.omitted_lines, 41);
        assert_eq!(outcome.stash_writes.len(), 1);
        assert_eq!(store.calls(), 1);

        let after_tokens = estimate_tokens(&outcome.output);
        if method == RecoveryMethod::Shell {
            assert_eq!(before_tokens, 693);
            assert_eq!(after_tokens, 132);
        }
        assert!(
            after_tokens * 2 < before_tokens,
            "expected >50% token reduction: before={before_tokens}, after={after_tokens}"
        );
        assert!(outcome.output.contains("RUN  v3.2.4 /workspace/app"));
        assert!(outcome.output.contains("Test Files  45 passed (45)"));
        assert!(outcome.output.contains("Duration  2.14s"));
        assert!(outcome.output.contains("41 passing test lines omitted."));
        assert_eq!(expand_markers(&outcome, &store, &method), input);
    }

    // Without recovery or store, no passing lines are dropped.
    let store = RecordingStore::new(None);
    let no_recovery =
        BuildLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::None);
    assert_eq!(no_recovery.output, input);
    assert!(no_recovery.operations.is_empty());
    assert_eq!(no_recovery.recoverability, crate::Recoverability::Lossless);
    assert_eq!(store.calls(), 0);

    let no_store = BuildLogCompressor.compress_with_recovery(&input, None, &RecoveryMethod::Shell);
    assert_eq!(no_store.output, input);
    assert!(no_store.operations.is_empty());
}

#[test]
fn mixed_pass_and_fail_run_compacts_passing_runs_and_preserves_every_diagnostic() {
    let input = mixed_pass_fail_vitest_log();
    let before_tokens = estimate_tokens(&input);

    for mode in [BuildLogMode::Success, BuildLogMode::DiagnosticFailure] {
        let store = RecordingStore::new(None);
        let outcome = BuildLogCompressor.compress_with_options(
            &input,
            Some(&store),
            &RecoveryMethod::Shell,
            mode,
        );
        assert_eq!(outcome.operations, [BuildLogOperation::Reduction]);
        assert_eq!(outcome.recoverability, crate::Recoverability::Retrievable);
        assert_eq!(outcome.metrics.omitted_blocks, 2);
        assert_eq!(outcome.metrics.omitted_lines, 32);
        assert_eq!(outcome.stash_writes.len(), 2);
        assert_eq!(before_tokens, 921);
        assert_eq!(estimate_tokens(&outcome.output), 519);
        assert_eq!(
            expand_markers(&outcome, &store, &RecoveryMethod::Shell),
            input
        );

        for required in [
            "RUN  v3.2.4 /workspace/app",
            "stderr | src/auth/session.test.ts > session > rejects expired token",
            "Warning: token clock skew exceeded tolerance (42ms)",
            "✓ synthetic console line inside stderr (1 test) 1ms",
            "stdout | src/auth/session.test.ts > session > rejects expired token",
            "debug: issuing retry verification request",
            "❯ src/auth/session.test.ts (5 tests | 1 failed) 34ms",
            "× session > rejects expired token 18ms",
            "→ expected 200 to be 401 // Object.is equality",
            "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯",
            "FAIL  src/auth/session.test.ts > session > rejects expired token",
            "AssertionError: expected 200 to be 401 // Object.is equality",
            "- Expected",
            "+ Received",
            "- 401",
            "+ 200",
            "✓ diff snippet line that must remain verbatim (2 tests) 1ms",
            "❯ src/auth/session.test.ts:42:21",
            "41|   expect(res.status).toBe(401)",
            "at verifyToken (src/auth/verify.ts:18:11)",
            "Test Files  1 failed | 40 passed (41)",
            "Tests  1 failed | 324 passed (325)",
            "Start at  10:14:22",
            "Duration  2.41s",
            "Transform  310ms",
        ] {
            assert!(
                outcome.output.contains(required),
                "mode {mode:?} dropped diagnostic: {required}"
            );
        }
    }
}

#[test]
fn verbose_passing_runs_and_diagnostic_failure_fact_guards_behave_safely() {
    let mut input = String::from(" RUN  v3.2.4 /workspace/app\n\n");
    for idx in 1..=14 {
        input.push_str(&format!(
            " ✓ src/math.test.ts > arithmetic > evaluates expression case {idx:02} 2ms\n"
        ));
    }
    // Risky verbose passing line containing a file:line and exception name
    // that FactInvariantGuard tracks in DiagnosticFailure mode.
    input.push_str(
        " ✓ src/math.test.ts > arithmetic > formats TypeError: divide at src/math.ts:19 1ms\n",
    );
    for idx in 15..=28 {
        input.push_str(&format!(
            " ✓ src/math.test.ts > arithmetic > evaluates expression case {idx:02} 2ms\n"
        ));
    }
    input.push_str("\n Test Files  1 passed (1)\n      Tests  29 passed (29)\n");

    let store = RecordingStore::new(None);
    let failure_out = BuildLogCompressor.compress_with_options(
        &input,
        Some(&store),
        &RecoveryMethod::Shell,
        BuildLogMode::DiagnosticFailure,
    );
    assert_eq!(failure_out.metrics.omitted_blocks, 2);
    assert!(
        failure_out
            .output
            .contains("formats TypeError: divide at src/math.ts:19 1ms")
    );
    assert_eq!(
        expand_markers(&failure_out, &store, &RecoveryMethod::Shell),
        input
    );
}

#[test]
fn ansi_sgr_cleanup_and_second_pass_are_clean_and_idempotent() {
    let plain = passing_vitest_log(25);
    let colored = plain
        .split_inclusive('\n')
        .map(|line| format!("\x1b[32m{}\x1b[0m\n", line.trim_end_matches('\n')))
        .collect::<String>();

    let store = RecordingStore::new(None);
    let first =
        BuildLogCompressor.compress_with_recovery(&colored, Some(&store), &RecoveryMethod::Shell);
    assert_eq!(
        first.operations,
        [
            BuildLogOperation::TerminalCleanup,
            BuildLogOperation::Reduction
        ]
    );
    assert_eq!(first.recoverability, crate::Recoverability::Retrievable);
    let payload = store.retrieve(&first.stash_writes[0].key).unwrap().unwrap();
    assert!(!payload.contains('\x1b'));
    assert_eq!(
        expand_markers(&first, &store, &RecoveryMethod::Shell),
        plain
    );

    let calls_after_first = store.calls();
    let second = BuildLogCompressor.compress_with_recovery(
        &first.output,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(second.output, first.output);
    assert!(second.operations.is_empty());
    assert!(second.stash_writes.is_empty());
    assert_eq!(second.metrics.omitted_lines, 0);
    assert_eq!(store.calls(), calls_after_first);
}

#[test]
fn crlf_non_sgr_controls_and_oversized_lines_are_safely_isolated() {
    let base = passing_vitest_log(15);
    let crlf = base.replace('\n', "\r\n");
    assert!(!vitest::detect(
        &crlf
            .split_terminator('\n')
            .map(str::to_owned)
            .collect::<Vec<_>>()
    ));

    let oversized_line = format!(" ✓ src/{}.test.ts (1 test) 1ms\n", "a".repeat(4200));
    let with_oversized = format!(
        " RUN  v3.2.4 /workspace/app\n\n{}{oversized_line}{}\n Test Files  25 passed (25)\n      Tests  200 passed (200)\n",
        passing_spec_run(1, 12),
        passing_spec_run(13, 12),
    );
    let store = RecordingStore::new(None);
    let outcome = BuildLogCompressor.compress_with_recovery(
        &with_oversized,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert!(outcome.output.contains(&oversized_line));
    assert_eq!(outcome.metrics.omitted_blocks, 2);
    assert_eq!(
        expand_markers(&outcome, &store, &RecoveryMethod::Shell),
        with_oversized
    );

    let with_bell = format!(
        " RUN  v3.2.4 /workspace/app\n\n{} ✓ src/bell\x07.test.ts (1 test) 1ms\n{}\n Test Files  25 passed (25)\n      Tests  200 passed (200)\n",
        passing_spec_run(1, 12),
        passing_spec_run(13, 12),
    );
    let store2 = RecordingStore::new(None);
    let outcome2 = BuildLogCompressor.compress_with_recovery(
        &with_bell,
        Some(&store2),
        &RecoveryMethod::Shell,
    );
    assert!(outcome2.output.contains("bell\x07.test.ts"));
    assert_eq!(outcome2.metrics.omitted_blocks, 2);
    assert_eq!(
        expand_markers(&outcome2, &store2, &RecoveryMethod::Shell),
        with_bell
    );
}

#[test]
fn stash_failure_returns_unchanged_lossless_output_with_error_count() {
    let input = mixed_pass_fail_vitest_log();
    for fail_after in [0, 1] {
        let store = RecordingStore::new(Some(fail_after));
        let outcome =
            BuildLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);
        assert_eq!(outcome.output, input);
        assert!(outcome.operations.is_empty());
        assert_eq!(outcome.recoverability, crate::Recoverability::Lossless);
        assert_eq!(outcome.metrics.stash_errors, 1);
        assert_eq!(outcome.metrics.omitted_blocks, 0);
        assert_eq!(outcome.stash_writes.len(), fail_after);
    }
}

#[test]
fn caps_omission_blocks_at_twenty_four_and_expands_identically() {
    let mut input = String::from(" RUN  v3.2.4 /workspace/app\n\n");
    for group in 0..26 {
        input.push_str(&passing_spec_run(group * 20 + 1, 12));
        input.push_str(&format!(
            "stderr | src/group_{group:02}.test.ts > group > notice\n\
             warning: group {group:02} diagnostic line\n\n\
             \x20❯ src/group_{group:02}.test.ts (2 tests | 1 failed) 12ms\n\
             \x20  × group {group:02} failure 3ms\n"
        ));
    }
    input.push_str(
        " Test Files  26 failed | 312 passed (338)\n      Tests  26 failed | 2522 passed (2548)\n",
    );

    let store = RecordingStore::new(None);
    let pass1 =
        BuildLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);
    assert_eq!(pass1.metrics.omitted_blocks, 24);
    assert_eq!(pass1.metrics.omitted_lines, 192);
    assert_eq!(store.calls(), 24);
    assert_eq!(
        expand_markers(&pass1, &store, &RecoveryMethod::Shell),
        input
    );

    // Due to the shared per-pass MAX_OMISSION_BLOCKS = 24 cap, a second pass
    // compacts only the 2 previously uncompacted 12-row groups (16 lines) while
    // leaving all 24 already-omitted blocks untouched (no nested omissions).
    let pass2 = BuildLogCompressor.compress_with_recovery(
        &pass1.output,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(pass2.metrics.omitted_blocks, 2);
    assert_eq!(pass2.metrics.omitted_lines, 16);
    assert_eq!(pass2.stash_writes.len(), 2);
    assert_eq!(store.calls(), 26);
    // All 24 pass-1 hashes remain unchanged in pass2.output, and all 26 markers
    // expand cleanly from Stash back to the original input.
    for write in &pass1.stash_writes {
        assert!(pass2.output.contains(&write.key));
    }
    let mut restored = String::new();
    let mut total_markers = 0usize;
    for line in pass2.output.split_inclusive('\n') {
        let hashes = recovery_hashes(line, &RecoveryMethod::Shell);
        if hashes.is_empty() {
            restored.push_str(line);
        } else {
            total_markers += hashes.len();
            restored.push_str(&store.retrieve(hashes[0]).unwrap().unwrap());
        }
    }
    assert_eq!(total_markers, 26);
    assert_eq!(restored, input);

    // Once <= 24 omission blocks remain, a subsequent pass is strictly idempotent.
    let pass3 = BuildLogCompressor.compress_with_recovery(
        &pass2.output,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(pass3.output, pass2.output);
    assert!(pass3.operations.is_empty());
    assert!(pass3.stash_writes.is_empty());
    assert_eq!(store.calls(), 26);
}

#[test]
fn failing_jest_shell_prompts_and_generic_cross_lists_do_not_route_to_vitest() {
    let failing_jest = concat!(
        "FAIL src/api.test.ts\n",
        "  ✕ api.getUser returns 200 (12 ms)\n",
        "  ✕ api.createUser returns 201 (8 ms)\n",
        "PASS src/ok.test.ts\n",
        "Test Suites: 1 failed, 1 passed, 2 total\n",
        "Tests:       2 failed, 1 passed, 3 total\n",
        "Snapshots:   0 total\n",
        "Time:        1.42 s\n",
    );
    assert!(
        matches!(
            detect_log(failing_jest).route,
            Some(DetectedRoute::Scored(BuildLogFormat::Jest))
        ),
        "failing Jest log was hijacked: {:?}",
        detect_log(failing_jest).route
    );

    let shell_transcript = "❯ ./scripts/build.sh\n❯ ./scripts/test.sh\n";
    let generic_cross_errors = "× src/a.ts failed to compile\n× src/b.ts failed to compile\n";
    for non_vitest in [shell_transcript, generic_cross_errors] {
        assert!(
            !BuildLogCompressor::detect(non_vitest),
            "should not detect as build log:\n{non_vitest}"
        );
    }
}

#[test]
fn verbose_failure_does_not_swallow_following_passing_specs_and_keeps_go_fail_anchor() {
    let mut input = String::from(" RUN  v3.2.4 /workspace/app\n\n");
    for idx in 1..=12 {
        input.push_str(&format!(
            " ✓ src/a.test.ts > suite > passing before failure case {idx:02} 2ms\n"
        ));
    }
    input.push_str(concat!(
        " × src/b.test.ts > suite > broken 15ms\n",
        "   → expected true to be false\n",
    ));
    for idx in 1..=12 {
        input.push_str(&format!(
            " ✓ src/c.test.ts > suite > passing after failure case {idx:02} 2ms\n"
        ));
    }
    input.push_str(" ✓ src/d.test.ts > suite > parses --- FAIL: TestFoo output 1ms\n");
    for idx in 13..=24 {
        input.push_str(&format!(
            " ✓ src/c.test.ts > suite > passing after failure case {idx:02} 2ms\n"
        ));
    }
    input.push_str(
        "\n Test Files  1 failed | 3 passed (4)\n      Tests  1 failed | 37 passed (38)\n",
    );

    let store = RecordingStore::new(None);
    let outcome = BuildLogCompressor.compress_with_options(
        &input,
        Some(&store),
        &RecoveryMethod::Shell,
        BuildLogMode::DiagnosticFailure,
    );
    assert_eq!(outcome.metrics.omitted_blocks, 3);
    assert!(
        outcome
            .output
            .contains("× src/b.test.ts > suite > broken 15ms")
    );
    assert!(outcome.output.contains("→ expected true to be false"));
    assert!(
        outcome
            .output
            .contains("parses --- FAIL: TestFoo output 1ms")
    );
    assert_eq!(
        expand_markers(&outcome, &store, &RecoveryMethod::Shell),
        input
    );
}

fn multiline_stderr_fixture(with_surrounding_passing_files: bool) -> String {
    let mut out = String::from(" RUN  v3.2.7 /workspace/app\n\n");
    if with_surrounding_passing_files {
        out.push_str(&passing_spec_run(1, 12));
    }
    out.push_str(
        "stderr | multiline.test.js > prints a test report before a failing assertion\n\
         Nested test report:\n\
         \n",
    );
    for idx in 0..12 {
        out.push_str(&format!(
            " ✓ reports/child_{idx:02}.test.ts (4 tests) 12ms\n"
        ));
    }
    out.push_str(concat!(
        "\n",
        " ❯ multiline.test.js (1 test | 1 failed) 18ms\n",
        "   × prints a test report before a failing assertion 14ms\n",
        "     → expected 1 to be 2 // Object.is equality\n",
    ));
    if with_surrounding_passing_files {
        out.push_str(&passing_spec_run(13, 12));
    }
    out.push_str(concat!(
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n",
        "\n",
        " FAIL  multiline.test.js > prints a test report before a failing assertion\n",
        "AssertionError: expected 1 to be 2 // Object.is equality\n",
        "\n",
        "- Expected\n",
        "+ Received\n",
        "\n",
        "- 2\n",
        "+ 1\n",
        "  exit code: 1\n",
        " ✓ diff_context_after_exit_code.test.ts (4 tests) 12ms\n",
        "\n",
        " ❯ multiline.test.js:6:13\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n",
        "\n",
        " Test Files  1 failed (1)\n",
        "      Tests  1 failed (1)\n",
        "   Start at  10:14:22\n",
        "   Duration  210ms (transform 24ms, setup 0ms, collect 18ms, tests 18ms, environment 0ms, prepare 45ms)\n",
    ));
    out
}

#[test]
fn multiline_stderr_with_blank_lines_and_indented_failure_context_stays_verbatim() {
    let standalone = multiline_stderr_fixture(false);
    for mode in [BuildLogMode::Success, BuildLogMode::DiagnosticFailure] {
        let store = RecordingStore::new(None);
        let outcome = BuildLogCompressor.compress_with_options(
            &standalone,
            Some(&store),
            &RecoveryMethod::Shell,
            mode,
        );
        assert_eq!(outcome.output, standalone);
        assert_eq!(outcome.metrics.omitted_blocks, 0);
        assert!(outcome.stash_writes.is_empty());
    }

    let mixed = multiline_stderr_fixture(true);
    let store = RecordingStore::new(None);
    let outcome = BuildLogCompressor.compress_with_options(
        &mixed,
        Some(&store),
        &RecoveryMethod::Shell,
        BuildLogMode::DiagnosticFailure,
    );
    assert_eq!(outcome.metrics.omitted_blocks, 2);
    for idx in 0..12 {
        assert!(
            outcome
                .output
                .contains(&format!(" ✓ reports/child_{idx:02}.test.ts (4 tests) 12ms")),
            "stderr line child_{idx:02} was omitted"
        );
    }
    assert!(outcome.output.contains("  exit code: 1"));
    assert!(
        outcome
            .output
            .contains(" ✓ diff_context_after_exit_code.test.ts (4 tests) 12ms")
    );
    let stderr_start = outcome.output.find("stderr | multiline.test.js").unwrap();
    let failed_row = outcome.output.find(" ❯ multiline.test.js").unwrap();
    assert!(!outcome.output[stderr_start..failed_row].contains("passing test lines omitted."));
    assert_eq!(
        expand_markers(&outcome, &store, &RecoveryMethod::Shell),
        mixed
    );
}

#[test]
fn failed_file_blank_line_keeps_ambiguous_continuations_verbatim() {
    let mut input = String::from(concat!(
        " RUN  v3.2.7 /workspace/app\n\n",
        " ❯ src/broken.test.ts (13 tests | 1 failed) 18ms\n",
        "   × failing case 4ms\n",
        "     → expected true to be false\n",
        "\n",
    ));
    for idx in 0..12 {
        input.push_str(&format!(
            "   ✓ ambiguous continuation case {idx:02} after blank line 1ms\n"
        ));
    }
    input.push_str(&passing_spec_run(1, 12));
    input.push_str(
        "\n Test Files  1 failed | 12 passed (13)\n      Tests  1 failed | 109 passed (110)\n",
    );

    let store = RecordingStore::new(None);
    let outcome = BuildLogCompressor.compress_with_options(
        &input,
        Some(&store),
        &RecoveryMethod::Shell,
        BuildLogMode::DiagnosticFailure,
    );
    assert_eq!(outcome.metrics.omitted_blocks, 1);
    for idx in 0..12 {
        assert!(outcome.output.contains(&format!(
            "ambiguous continuation case {idx:02} after blank line 1ms"
        )));
    }
    assert_eq!(
        expand_markers(&outcome, &store, &RecoveryMethod::Shell),
        input
    );
}

fn fenced_failing_vitest_tree_markdown() -> String {
    let mut out = String::from(concat!(
        "# Captured Vitest example\n",
        "```text\n",
        " RUN  v3.2.7 /workspace/repro\n",
        "\n",
        " ❯ tree.test.js (13 tests | 1 failed) 18ms\n",
    ));
    for idx in 0..12 {
        out.push_str(&format!(
            "   ✓ ordinary passing test case {idx} with descriptive title 1ms\n"
        ));
    }
    out.push_str(concat!(
        "   × failing case 4ms\n",
        "     → expected true to be false\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n",
        "\n",
        " FAIL  tree.test.js > failing case\n",
        "AssertionError: expected true to be false\n",
        " ❯ tree.test.js:5:37\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n",
        "\n",
        " Test Files  1 failed (1)\n",
        "      Tests  1 failed | 12 passed (13)\n",
        "   Start at  10:14:22\n",
        "   Duration  140ms\n",
        "```\n",
    ));
    out
}

#[test]
fn fenced_failing_vitest_tree_and_prose_excerpts_do_not_route_to_jest_or_reduce() {
    let fenced = fenced_failing_vitest_tree_markdown();
    let tilde_fenced = fenced
        .replace("```text\n", "~~~text\n")
        .replace("```\n", "~~~\n");
    let prose_excerpt = concat!(
        "Vitest output example:\n",
        " ❯ tree.test.js (13 tests | 1 failed) 18ms\n",
        "   ✓ ordinary passing test case 0 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 1 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 2 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 3 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 4 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 5 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 6 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 7 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 8 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 9 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 10 with descriptive title 1ms\n",
        "   ✓ ordinary passing test case 11 with descriptive title 1ms\n",
        "   × failing case 4ms\n",
    );
    let large_fenced = format!(
        "# Captured long Vitest example\n```text\n{}\n ❯ tree.test.js (13 tests | 1 failed) 18ms\n{}   × failing case 4ms\n```\n",
        passing_spec_run(1, 220),
        (0..12)
            .map(|idx| format!(
                "   ✓ ordinary passing test case {idx} with descriptive title 1ms\n"
            ))
            .collect::<String>(),
    );

    for sample in [fenced, tilde_fenced, prose_excerpt.to_owned(), large_fenced] {
        assert!(
            !BuildLogCompressor::detect(&sample),
            "fenced/prose Vitest snippet falsely detected:\n{sample}"
        );
        assert!(
            detect_log(&sample).route.is_none(),
            "fenced/prose Vitest snippet routed to {:?}:\n{sample}",
            detect_log(&sample).route
        );
        let store = RecordingStore::new(None);
        let outcome = BuildLogCompressor.compress_with_recovery(
            &sample,
            Some(&store),
            &RecoveryMethod::Shell,
        );
        assert_eq!(outcome.output, sample);
        assert!(outcome.operations.is_empty());
        assert!(outcome.stash_writes.is_empty());
    }
}

fn failing_tree_with_prefix(header_row: &str, passing_count: usize) -> String {
    let mut out = String::from(" RUN  v3.2.7 /workspace/repro\n\n");
    out.push_str(header_row);
    out.push('\n');
    for idx in 1..=passing_count {
        out.push_str(&format!("   ✓ suite > passing case {idx} 1ms\n"));
    }
    out.push_str(concat!(
        "   × suite > the failing case 5ms\n",
        "     → expected 1 to be 2 // Object.is equality\n",
        "\n",
        "⎯⎯⎯⎯⎯⎯⎯ Failed Tests 1 ⎯⎯⎯⎯⎯⎯⎯\n\n",
        " FAIL  failing case\n",
        "AssertionError: expected 1 to be 2 // Object.is equality\n",
        "- Expected\n",
        "+ Received\n",
        "- 2\n",
        "+ 1\n",
        "⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯⎯[1/1]⎯\n\n",
        " Test Files  1 failed (1)\n",
        "      Tests  1 failed | 14 passed (15)\n",
        "   Start at  10:14:22\n",
        "   Duration  140ms\n",
    ));
    out
}

#[test]
fn spaced_path_and_spaced_project_tag_failing_file_trees_stay_verbatim() {
    let spaced_path = failing_tree_with_prefix(
        " ❯ space dir/nested/spaced.test.js (15 tests | 1 failed) 12ms",
        14,
    );
    let piped_project = failing_tree_with_prefix(
        " ❯ |unit tests| proj/tagged.test.js (15 tests | 1 failed) 14ms",
        14,
    );
    let bracketed_project = failing_tree_with_prefix(
        " ❯ [unit tests] proj/tagged.test.js (15 tests | 1 failed) 14ms",
        14,
    );

    for fixture in [&spaced_path, &piped_project, &bracketed_project] {
        for mode in [BuildLogMode::Success, BuildLogMode::DiagnosticFailure] {
            let store = RecordingStore::new(None);
            let outcome = BuildLogCompressor.compress_with_options(
                fixture,
                Some(&store),
                &RecoveryMethod::Shell,
                mode,
            );
            assert_eq!(outcome.output, *fixture, "mode={mode:?}");
            assert_eq!(outcome.metrics.omitted_blocks, 0, "mode={mode:?}");
            assert_eq!(outcome.metrics.omitted_lines, 0, "mode={mode:?}");
            assert!(outcome.stash_writes.is_empty(), "mode={mode:?}");
        }
    }

    // Passing spaced-path and spaced-project rows compact cleanly while adjacent
    // failing file trees keep all 14 nested passing rows + failure row verbatim.
    let mut mixed = String::from(" RUN  v3.2.7 /workspace/repro\n\n");
    for idx in 1..=12 {
        mixed.push_str(&format!(
            " ✓ space dir/nested/pass_{idx:02}.test.js (4 tests) 8ms\n"
        ));
    }
    mixed.push_str(" ❯ space dir/nested/spaced.test.js (15 tests | 1 failed) 12ms\n");
    for idx in 1..=14 {
        mixed.push_str(&format!("   ✓ spaced suite > passing case {idx} 1ms\n"));
    }
    mixed.push_str(concat!(
        "   × spaced suite > the failing case 5ms\n",
        "     → expected 1 to be 2 // Object.is equality\n",
    ));
    for idx in 1..=12 {
        mixed.push_str(&format!(
            " ✓ |unit tests| proj/ok_{idx:02}.test.js (4 tests) 9ms\n"
        ));
    }
    mixed.push_str(" ❯ |unit tests| proj/tagged.test.js (15 tests | 1 failed) 14ms\n");
    for idx in 1..=14 {
        mixed.push_str(&format!("   ✓ tagged suite > passing case {idx} 1ms\n"));
    }
    mixed.push_str(concat!(
        "   × tagged suite > the failing case 5ms\n",
        "     → expected 1 to be 2 // Object.is equality\n",
        "\n Test Files  2 failed | 24 passed (26)\n",
        "      Tests  2 failed | 124 passed (126)\n",
    ));

    for mode in [BuildLogMode::Success, BuildLogMode::DiagnosticFailure] {
        let store = RecordingStore::new(None);
        let outcome = BuildLogCompressor.compress_with_options(
            &mixed,
            Some(&store),
            &RecoveryMethod::Shell,
            mode,
        );
        assert_eq!(outcome.metrics.omitted_blocks, 2, "mode={mode:?}");
        for idx in 1..=14 {
            assert!(
                outcome
                    .output
                    .contains(&format!("   ✓ spaced suite > passing case {idx} 1ms"))
            );
            assert!(
                outcome
                    .output
                    .contains(&format!("   ✓ tagged suite > passing case {idx} 1ms"))
            );
        }
        assert!(
            outcome
                .output
                .contains("   × spaced suite > the failing case 5ms")
        );
        assert!(
            outcome
                .output
                .contains("   × tagged suite > the failing case 5ms")
        );
        assert_eq!(
            expand_markers(&outcome, &store, &RecoveryMethod::Shell),
            mixed
        );
    }

    // Project tag boundary guards and uncounted prompt safety via vitest::plan.
    for valid_tag in ["|unit tests|", "[unit tests]"] {
        let row = format!(" ✓ {valid_tag} a.test.js (4 tests) 8ms\n");
        let plan = vitest::plan(&[&row], BuildLogMode::Success);
        assert_eq!(
            plan.roles,
            [LineRole::Routine(RoutineFamily::VitestPass)],
            "valid tag rejected: {valid_tag}"
        );
    }
    let long_tag = format!("|{}|", "x".repeat(65));
    for bad_tag in [
        "||",
        "|   |",
        "[   ]",
        "|a\tb|",
        "|a|b|",
        "[a[b]]",
        long_tag.as_str(),
    ] {
        let row = format!(" ✓ {bad_tag} a.test.js (4 tests) 8ms\n");
        let plan = vitest::plan(&[&row], BuildLogMode::Success);
        assert_eq!(
            plan.roles,
            [LineRole::Unknown],
            "invalid tag unexpectedly accepted: {bad_tag}"
        );
    }

    for non_failing_tree in [
        " ❯ ./scripts/build.sh now\n",
        " ❯ echo hello world\n",
        " ❯ plain prose. (3 tests | 1 failed) 1ms\n",
        " ❯  leading/space.test.js (3 tests | 1 failed) 1ms\n",
    ] {
        let plan = vitest::plan(
            &[non_failing_tree, "   ✓ indented line 1ms\n"],
            BuildLogMode::Success,
        );
        assert_eq!(
            plan.roles,
            [LineRole::Diagnostic, LineRole::Unknown],
            "non-tree line entered FailedFile: {non_failing_tree}"
        );
    }
}
