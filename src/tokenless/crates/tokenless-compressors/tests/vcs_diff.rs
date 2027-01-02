use std::fmt::Write as _;

use tokenless_ccr::{InMemoryStore, RecoveryMethod, StashError, StashStore, StashWrite};
use tokenless_compressors::{DiffCompressor, DiffOperation, Recoverability, vcs};

const GIT_HEAD: &str = "diff --git a/src/lib.rs b/src/lib.rs\n\
    index 1234567..89abcde 100644\n\
    --- a/src/lib.rs\n\
    +++ b/src/lib.rs\n";

struct FailingStore;

impl StashStore for FailingStore {
    fn stash(&self, _content: &str) -> Result<StashWrite, StashError> {
        Err(StashError::Backend("disk full".into()))
    }

    fn retrieve(&self, _key: &str) -> Result<Option<String>, StashError> {
        Ok(None)
    }

    fn delete(&self, _key: &str, _generation: u64) -> Result<bool, StashError> {
        Ok(false)
    }

    fn len(&self) -> usize {
        0
    }

    fn evict_expired(&self) -> Result<usize, StashError> {
        Ok(0)
    }
}

fn croppable_hunk(width: usize) -> String {
    format!(
        "@@ -1,12 +1,12 @@ fn demo()\n{}-old_value\n+new_value\n tail_line\n",
        format!(" {}\n", "c".repeat(width)).repeat(10)
    )
}

fn large_croppable_hunk(width: usize) -> String {
    format!(
        "@@ -1,82 +1,82 @@ fn demo()\n{}-old_value\n+new_value\n tail_line\n",
        format!(" {}\n", "c".repeat(width)).repeat(80)
    )
}

fn colored_git_diff_with_lines(context_lines: usize, width: usize) -> String {
    let total = context_lines + 2;
    let mut out = format!(
        "\x1b[1mdiff --git a/src/lib.rs b/src/lib.rs\x1b[m\n\
         \x1b[1mindex 1234567..89abcde 100644\x1b[m\n\
         \x1b[1m--- a/src/lib.rs\x1b[m\n\
         \x1b[1m+++ b/src/lib.rs\x1b[m\n\
         \x1b[36m@@ -1,{total} +1,{total} @@\x1b[m \x1b[mfn demo()\x1b[m\n",
    );
    for _ in 0..context_lines {
        let _ = writeln!(out, " {}\x1b[m", "c".repeat(width));
    }
    out.push_str(
        "\x1b[31m-old_value\x1b[m\n\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\n tail_line\x1b[m\n",
    );
    out
}

fn colored_git_diff(width: usize) -> String {
    colored_git_diff_with_lines(10, width)
}

fn colored_git_diff_unambiguous(width: usize) -> String {
    colored_git_diff(width).replace(
        "\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\n",
        "\x1b[32m+new_value\x1b[m\n",
    )
}

fn large_colored_git_diff(width: usize) -> String {
    colored_git_diff_with_lines(80, width)
}

fn large_colored_git_diff_unambiguous(width: usize) -> String {
    large_colored_git_diff(width).replace(
        "\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\n",
        "\x1b[32m+new_value\x1b[m\n",
    )
}

#[test]
fn ansi_cleanup_runs_in_stage1_without_recovery_and_with_zero_stash_writes() {
    let unambiguous = colored_git_diff_unambiguous(40);
    let ambiguous = colored_git_diff(40);
    let store = InMemoryStore::new();

    for (stash, recovery) in [
        (None, RecoveryMethod::Shell),
        (Some(&store as &dyn StashStore), RecoveryMethod::None),
    ] {
        // Unambiguous colored Git diffs (e.g. `--ws-error-highlight=none`) run
        // Stage 1 losslessly with zero Stash writes and zero leftover ANSI.
        let outcome = DiffCompressor.compress_with_recovery(&unambiguous, stash, &recovery);
        assert_eq!(outcome.operations, [DiffOperation::TerminalCleanup]);
        assert_eq!(outcome.recoverability, Recoverability::Lossless);
        assert!(outcome.stash_writes.is_empty());
        assert!(outcome.lossless_fallback.is_none());
        assert_eq!(outcome.metrics.stash_errors, 0);
        assert!(outcome.output.starts_with(GIT_HEAD));
        assert!(outcome.output.contains("-old_value\n+new_value\n"));
        assert!(!outcome.output.contains('\x1b'));

        // Default colored Git diffs with `+` sign-split framing are ambiguous
        // with `--ws-error-highlight=none` literal bytes, so Stage 1 passes
        // them through completely intact instead of emitting half-stripped lines.
        let passthrough = DiffCompressor.compress_with_recovery(&ambiguous, stash, &recovery);
        assert!(passthrough.operations.is_empty());
        assert_eq!(passthrough.recoverability, Recoverability::Lossless);
        assert!(passthrough.stash_writes.is_empty());
        assert_eq!(passthrough.output, ambiguous);
    }
    assert_eq!(store.len(), 0);
}

#[test]
fn ansi_diff_with_croppable_context_produces_stage2_and_lossless_fallback() {
    let store = InMemoryStore::new();

    // Unambiguous colored Git diff: Stage 2 cleans + crops AND provides a clean
    // Stage 1 lossless fallback for error-path rejection.
    let unambiguous = large_colored_git_diff_unambiguous(80);
    let outcome = DiffCompressor.compress(&unambiguous, Some(&store));
    assert_eq!(
        outcome.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert_eq!(outcome.stash_writes.len(), 1);
    assert_eq!(outcome.metrics.stash_errors, 0);
    assert!(!outcome.output.contains('\x1b'));
    assert!(outcome.output.contains("-old_value\n+new_value\n"));
    assert_eq!(
        store.retrieve(&outcome.stash_writes[0].key).unwrap(),
        Some(unambiguous)
    );
    let fallback = outcome
        .lossless_fallback
        .expect("unambiguous colored Stage 2 diff must provide Stage 1 lossless fallback");
    assert_eq!(fallback.operations, [DiffOperation::TerminalCleanup]);
    assert!(fallback.output.starts_with(GIT_HEAD));
    assert!(!fallback.output.contains('\x1b'));
    assert!(fallback.output.contains("-old_value\n+new_value\n"));
    assert_eq!(
        fallback.output.matches(&"c".repeat(80)).count(),
        80,
        "Stage 1 fallback must retain full context"
    );

    // Default colored Git diff with `+` sign-split: Stage 2 still cleans + crops
    // with the untouched original in Stash, while omitting Stage 1 fallback so
    // error-path rejection returns the raw original instead of a half-cleaned patch.
    let ambiguous = large_colored_git_diff(80);
    let outcome_amb = DiffCompressor.compress(&ambiguous, Some(&store));
    assert_eq!(
        outcome_amb.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert_eq!(outcome_amb.recoverability, Recoverability::Retrievable);
    assert_eq!(outcome_amb.stash_writes.len(), 1);
    assert!(!outcome_amb.output.contains('\x1b'));
    assert!(outcome_amb.output.contains("-old_value\n+new_value\n"));
    assert!(outcome_amb.lossless_fallback.is_none());
    assert_eq!(
        store.retrieve(&outcome_amb.stash_writes[0].key).unwrap(),
        Some(ambiguous)
    );
}

#[test]
fn colored_diff_prefers_stage1_without_stashing_when_stage2_adds_no_real_savings() {
    // 1-char context lines shrink only slightly in Stage 2, so adding the
    // recovery hint and wrapper is worse than keeping Stage 1 ANSI cleanup.
    let input = colored_git_diff_unambiguous(1);
    let store = InMemoryStore::new();

    let outcome = DiffCompressor.compress(&input, Some(&store));
    assert_eq!(outcome.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert!(!outcome.output.contains('\x1b'));
    assert_eq!(store.len(), 0);
}

#[test]
fn colored_diff_degrades_to_stage1_and_counts_error_when_stash_fails() {
    let unambiguous = large_colored_git_diff_unambiguous(80);
    let outcome = DiffCompressor.compress(&unambiguous, Some(&FailingStore));
    assert_eq!(outcome.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(outcome.metrics.stash_errors, 1);
    assert!(outcome.output.starts_with(GIT_HEAD));
    assert!(!outcome.output.contains('\x1b'));

    // Ambiguous `+` sign-split framing degrades to untouched raw input on Stash
    // failure rather than emitting a half-stripped patch.
    let ambiguous = large_colored_git_diff(80);
    let outcome_amb = DiffCompressor.compress(&ambiguous, Some(&FailingStore));
    assert!(outcome_amb.operations.is_empty());
    assert_eq!(outcome_amb.recoverability, Recoverability::Lossless);
    assert!(outcome_amb.stash_writes.is_empty());
    assert_eq!(outcome_amb.metrics.stash_errors, 1);
    assert_eq!(outcome_amb.output, ambiguous);
}

#[test]
fn stage2_strips_git_plus_sign_split_retrievably_when_profitable_without_cropping() {
    // 25 added lines with default Git `+` sign-split and no croppable context:
    // Stage 2 strips the uniform sign-splits, stashes the untouched original,
    // and emits `TerminalCleanup` + `Retrievable` without a context-cropped notice.
    let mut input = String::from(
        "\x1b[1mdiff --git a/new.rs b/new.rs\x1b[m\n\
         \x1b[1mnew file mode 100644\x1b[m\n\
         \x1b[1mindex 0000000..1234567\x1b[m\n\
         \x1b[1m--- /dev/null\x1b[m\n\
         \x1b[1m+++ b/new.rs\x1b[m\n\
         \x1b[36m@@ -0,0 +1,25 @@\x1b[m\n",
    );
    for i in 1..=25 {
        let _ = writeln!(input, "\x1b[32m+\x1b[m\x1b[32mfn item_{i}() {{}}\x1b[m");
    }
    let store = InMemoryStore::new();
    let outcome = DiffCompressor.compress(&input, Some(&store));
    assert_eq!(outcome.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert_eq!(outcome.stash_writes.len(), 1);
    assert!(!outcome.output.contains('\x1b'));
    assert!(!outcome.output.contains("[Diff context reduced"));
    assert!(outcome.output.contains("+fn item_25() {}\n"));
    assert_eq!(
        store.retrieve(&outcome.stash_writes[0].key).unwrap(),
        Some(input)
    );
}

#[test]
fn colored_short_diff_without_croppable_context_runs_stage1_only() {
    let input = "\x1b[1mdiff --git a/f b/f\x1b[m\n\
        \x1b[1mindex 123..456 100644\x1b[m\n\
        \x1b[1m--- a/f\x1b[m\n\
        \x1b[1m+++ b/f\x1b[m\n\
        \x1b[36m@@ -1 +1 @@\x1b[m\n\
        \x1b[31m-old\x1b[m\n\
        \x1b[32m+new\x1b[m\n";
    let store = InMemoryStore::new();
    let outcome = DiffCompressor.compress(input, Some(&store));
    assert_eq!(outcome.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(store.len(), 0);
    assert_eq!(
        outcome.output,
        "diff --git a/f b/f\nindex 123..456 100644\n--- a/f\n+++ b/f\n@@ -1 +1 @@\n-old\n+new\n"
    );
}

#[test]
fn git_show_preserves_commit_preamble_message_and_stat_while_cropping_diff() {
    let preamble = concat!(
        "commit 585fbdb91234567890abcdef1234567890abcdef (HEAD -> main, tag: v1.0)\n",
        "Author: Alice <alice@example.com>\n",
        "Date:   Thu Dec 3 14:00:00 2026 +0800\n",
        "\n",
        "    fix(diff): support git show preambles\n",
        "\n",
        "    Preserve commit metadata and optional stat summary verbatim.\n",
        "\n",
        " src/lib.rs | 2 +-\n",
        " 1 file changed, 1 insertion(+), 1 deletion(-)\n",
        "\n",
    );
    let input = format!("{preamble}{GIT_HEAD}{}", croppable_hunk(80));
    let view = vcs::diff::render(&input).expect("git show must crop");
    assert!(view.contains(preamble));
    assert!(view.contains("-old_value\n+new_value\n"));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));
}

#[test]
fn git_show_annotated_tag_and_multi_commit_log_p_crop_across_commits() {
    let tag_preamble = concat!(
        "tag v1.0.0\n",
        "Tagger: Release Bot <bot@example.com>\n",
        "Date:   Thu Dec 3 12:00:00 2026 +0800\n",
        "\n",
        "Release v1.0.0\n",
        "\n",
    );
    let empty_merge = concat!(
        "commit 1111111111111111111111111111111111111111\n",
        "Merge: 2222222 3333333\n",
        "Author: Alice <alice@example.com>\n",
        "Date:   Thu Dec 3 12:01:00 2026 +0800\n",
        "\n",
        "    Merge branch 'topic'\n",
        "\n",
    );
    let commit_one = concat!(
        "commit 4444444444444444444444444444444444444444\n",
        "Author: Bob <bob@example.com>\n",
        "Date:   Thu Dec 3 12:02:00 2026 +0800\n",
        "\n",
        "    feat: first commit\n",
        "\n",
    );
    let commit_two = concat!(
        "commit 5555555555555555555555555555555555555555\n",
        "Author: Carol <carol@example.com>\n",
        "Date:   Thu Dec 3 12:03:00 2026 +0800\n",
        "\n",
        "    feat: second commit\n",
        "\n",
    );
    let input = format!(
        "{tag_preamble}{empty_merge}{commit_one}{GIT_HEAD}{}\n{commit_two}{GIT_HEAD}{}",
        croppable_hunk(80),
        croppable_hunk(80),
    );
    let view = vcs::diff::render(&input).expect("multi-commit git log -p must crop");
    assert!(view.contains(tag_preamble));
    assert!(view.contains(empty_merge));
    assert!(view.contains(commit_one));
    assert!(view.contains(commit_two));
    assert_eq!(view.matches("@@ -9,4 +9,4 @@ fn demo()").count(), 2);
}

#[test]
fn git_format_patch_preserves_rfc2822_headers_and_trailing_signature() {
    let patch_head = concat!(
        "From 0123456789abcdef0123456789abcdef01234567 Mon Sep 17 00:00:00 2001\n",
        "From: Alice <alice@example.com>\n",
        "Date: Thu, 3 Dec 2026 14:00:00 +0800\n",
        "Subject: [PATCH] handle folded\n",
        " subject headers cleanly\n",
        "\n",
        "Patch body explanation.\n",
        "---\n",
        " src/lib.rs | 2 +-\n",
        " 1 file changed, 1 insertion(+), 1 deletion(-)\n",
        "\n",
    );
    let footer = "-- \n2.45.0\n";
    let input = format!("{patch_head}{GIT_HEAD}{}{footer}", croppable_hunk(80));
    let view = vcs::diff::render(&input).expect("format-patch must crop");
    assert!(view.contains(patch_head));
    assert!(view.strip_suffix("\n[End diff]").unwrap().ends_with(footer));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));
}

#[test]
fn prose_and_invalid_preambles_embedding_diff_fail_open_even_with_ansi() {
    let diff = format!("{GIT_HEAD}{}", croppable_hunk(80));
    let colored_diff = colored_git_diff(80);
    let invalid_cases = [
        // Markdown / prose quoting a diff.
        format!("# Example patch\n\nHere is what git printed:\n\n{diff}"),
        format!("\x1b[1m# Example patch\x1b[m\n\n{colored_diff}"),
        // commit header missing Author/From/Tagger/Date.
        format!("commit 585fbdb9\nMerge: 1111111 2222222\n\n    merge\n\n{diff}"),
        // Invalid commit hash or non-parenthesized suffix.
        format!("commit nothex!!\nAuthor: A <a@b>\nDate: now\n\n    msg\n\n{diff}"),
        format!("commit 585fbdb9 extra words\nAuthor: A <a@b>\nDate: now\n\n    msg\n\n{diff}"),
        // Invalid header line before blank separator.
        format!("commit 585fbdb9\nAuthor: A <a@b>\nRandomLine: nope\n\n{diff}"),
        // Plain git log without any diff section.
        "commit 585fbdb9\nAuthor: A <a@b>\nDate: Thu Dec 3 14:00:00 2026 +0800\n\n    no patch\n"
            .to_owned(),
    ];

    let store = InMemoryStore::new();
    for case in invalid_cases {
        let outcome = DiffCompressor.compress(&case, Some(&store));
        assert_eq!(outcome.output, case, "must fail open: {case:?}");
        assert!(outcome.operations.is_empty(), "case: {case:?}");
        assert!(outcome.stash_writes.is_empty());
    }
    assert_eq!(store.len(), 0);
}

#[test]
fn bare_unified_diff_u_and_diff_ru_crop_context_and_preserve_headers() {
    let single = format!(
        "--- old/lib.rs\t2026-12-03 10:00:00.000000000 +0800\n\
         +++ new/lib.rs\t2026-12-03 10:01:00.000000000 +0800\n{}",
        croppable_hunk(80)
    );
    let view = vcs::diff::render(&single).expect("bare diff -u must crop");
    assert!(view.contains("--- old/lib.rs\t2026-12-03 10:00:00.000000000 +0800\n"));
    assert!(view.contains("+++ new/lib.rs\t2026-12-03 10:01:00.000000000 +0800\n"));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));

    let recursive = format!(
        "diff -ru dir_a/lib.rs dir_b/lib.rs\n\
         --- dir_a/lib.rs\t2026-12-03 10:00:00\n\
         +++ dir_b/lib.rs\t2026-12-03 10:01:00\n\
         {}\
         Only in dir_b: extra.rs\n\
         Binary files dir_a/logo.png and dir_b/logo.png differ\n\
         diff -ru dir_a/added.rs dir_b/added.rs\n\
         --- /dev/null\t1970-01-01 00:00:00\n\
         +++ dir_b/added.rs\t2026-12-03 10:01:00\n\
         @@ -0,0 +1,2 @@\n\
         +fn added() {{}}\n\
         +fn more() {{}}\n",
        croppable_hunk(80)
    );
    let view = vcs::diff::render(&recursive).expect("diff -ru must crop");
    assert!(view.contains("diff -ru dir_a/lib.rs dir_b/lib.rs\n"));
    assert!(view.contains("Only in dir_b: extra.rs\n"));
    assert!(view.contains("Binary files dir_a/logo.png and dir_b/logo.png differ\n"));
    assert!(view.contains("+fn added() {}\n+fn more() {}\n"));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));

    // Invalid bare unified diffs fail open.
    assert!(vcs::diff::render("Only in dir_b: extra.rs\n").is_none());
    assert!(
        vcs::diff::render("--- a\n+++ b\n@@ -1,4 +1,4 @@\n a\n-b\n+c\n").is_none(),
        "mismatched hunk counts must fail open"
    );
}

#[test]
fn combined_merge_diffs_pass_through_verbatim_without_blocking_normal_sections() {
    let combined = concat!(
        "diff --cc src/merged.rs\n",
        "index 1111111,2222222..3333333\n",
        "--- a/src/merged.rs\n",
        "+++ b/src/merged.rs\n",
        "@@@ -1,4 -1,4 +1,4 @@@\n",
        "  keep_top\n",
        " -from_parent2\n",
        "- from_parent1\n",
        "+ from_parent2_kept\n",
        " +from_parent1_kept\n",
        "  keep_bottom\n",
    );
    let octopus = concat!(
        "diff --combined src/octo.rs\n",
        "index 111,222,333..444\n",
        "mode 100644,100644,100644..100755\n",
        "--- a/src/octo.rs\n",
        "+++ b/src/octo.rs\n",
        "@@@@ -1,2 -1,2 -1,2 +1,2 @@@@\n",
        "   shared\n",
        "---removed_all\n",
        "+++added_all\n",
    );

    // Standalone uncolored combined diff fails open unchanged.
    let store = InMemoryStore::new();
    let standalone = DiffCompressor.compress(combined, Some(&store));
    assert_eq!(standalone.output, combined);
    assert!(standalone.operations.is_empty());
    assert_eq!(store.len(), 0);

    // Standalone ANSI-colored combined diff still gets lossless Stage 1 cleanup.
    let colored_combined = format!("\x1b[1m{combined}\x1b[m");
    let cleaned = DiffCompressor.compress(&colored_combined, Some(&store));
    assert_eq!(cleaned.output, combined);
    assert_eq!(cleaned.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(cleaned.recoverability, Recoverability::Lossless);
    assert_eq!(store.len(), 0);

    // Combined sections alongside a normal diff stay verbatim while normal diff crops.
    let multi = format!(
        "commit 895dbdde09517096f3a6573a5612a7509ec51b57\n\
         Merge: 1111111 2222222\n\
         Author: Alice <alice@example.com>\n\
         Date:   Thu Dec 3 14:00:00 2026 +0800\n\
         \n\
             Merge branch 'feature'\n\
         \n\
         {combined}{octopus}\n\
         commit 9999999999999999999999999999999999999999\n\
         Author: Bob <bob@example.com>\n\
         Date:   Thu Dec 3 14:05:00 2026 +0800\n\
         \n\
             fix: regular commit\n\
         \n\
         {GIT_HEAD}{}",
        croppable_hunk(80)
    );
    let view = vcs::diff::render(&multi).expect("normal commit after merge diff must crop");
    assert!(view.contains(combined));
    assert!(view.contains(octopus));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));

    // Malformed combined diff (mixed +/- in one line) fails open.
    let malformed = "diff --cc src/bad.rs\n\
        index 111,222..333\n\
        --- a/src/bad.rs\n\
        +++ b/src/bad.rs\n\
        @@@ -1,1 -1,1 +1,1 @@@\n\
        +-illegal\n";
    assert!(vcs::diff::render(malformed).is_none());
}

#[test]
fn submodule_sections_and_dirty_notices_pass_through_verbatim() {
    let sub_update = "diff --git a/deps/sub b/deps/sub\n\
        index 1111111..2222222 160000\n\
        --- a/deps/sub\n\
        +++ b/deps/sub\n\
        @@ -1 +1 @@\n\
        -Subproject commit 1111111111111111111111111111111111111111\n\
        +Subproject commit 2222222222222222222222222222222222222222-dirty\n";
    let sub_new = "diff --git a/deps/added b/deps/added\n\
        new file mode 160000\n\
        index 0000000..3333333\n\
        --- /dev/null\n\
        +++ b/deps/added\n\
        @@ -0,0 +1 @@\n\
        +Subproject commit 3333333333333333333333333333333333333333\n";
    let notice = "Submodule deps/sub contains modified content\n\
        Submodule deps/sub contains untracked content\n";

    // Standalone uncolored submodule stays unchanged; standalone notice fails open.
    let store = InMemoryStore::new();
    assert!(
        DiffCompressor
            .compress(sub_update, Some(&store))
            .operations
            .is_empty()
    );
    assert!(
        DiffCompressor
            .compress(notice, Some(&store))
            .operations
            .is_empty()
    );

    // Alongside a croppable file, submodule sections and dirty notices stay verbatim.
    let combined = format!(
        "{notice}{sub_update}{sub_new}{GIT_HEAD}{}",
        croppable_hunk(80)
    );
    let view = vcs::diff::render(&combined).expect("normal file alongside submodule must crop");
    assert!(view.contains(notice));
    assert!(view.contains(sub_update));
    assert!(view.contains(sub_new));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));
}

#[test]
fn added_binary_summary_and_valid_git_binary_patch_preserve_in_render_while_malformed_fails_open() {
    let added_bin = "diff --git a/assets/icon.png b/assets/icon.png\n\
        new file mode 100644\n\
        index 0000000..1234567\n\
        Binary files /dev/null and b/assets/icon.png differ\n";
    let input = format!("{added_bin}{GIT_HEAD}{}", croppable_hunk(80));
    let view = vcs::diff::render(&input).expect("new binary summary must not block cropping");
    assert!(view.contains(added_bin));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));

    let valid_binary_section = "diff --git a/assets/icon.png b/assets/icon.png\n\
        index 0000000..1234567 100644\n\
        GIT binary patch\n\
        literal 4\n\
        LcmZQzU|<0R00031\n\
        \n";
    let binary_patch = format!("{valid_binary_section}{GIT_HEAD}{}", croppable_hunk(80));
    let rendered = vcs::diff::render(&binary_patch)
        .expect("valid GIT binary patch must pass through verbatim in render without poisoning");
    assert!(rendered.contains(valid_binary_section));
    assert!(rendered.contains("@@ -9,4 +9,4 @@ fn demo()"));

    // Truncated / malformed GIT binary patch must still fail open.
    let truncated_binary = format!(
        "diff --git a/assets/icon.png b/assets/icon.png\n\
         index 0000000..1234567 100644\n\
         GIT binary patch\n\
         literal 4\n\
         LcmZQzU|<0R00031\n\
         {GIT_HEAD}{}",
        croppable_hunk(80)
    );
    assert!(vcs::diff::render(&truncated_binary).is_none());
}

#[test]
fn literal_sgr_bytes_in_file_content_are_preserved_under_both_color_modes() {
    // Producer 1 (Git):
    // - `--color=never` with literal SGR stays untouched verbatim.
    // - Unambiguous `--color=always --ws-error-highlight=none` (normal content,
    //   zero residual SGR after outer framing strip) matches `--color=never`
    //   byte-for-byte in Stage 1 (`Lossless`, zero Stash).
    let git_never_literal = concat!(
        "diff --git a/f b/f\n",
        "index 1111111..2222222 100644\n",
        "--- a/f\n",
        "+++ b/f\n",
        "@@ -1,2 +1,3 @@\n",
        " ctx\x1b[m\n",
        "-old\n",
        "+red: \x1b[31mhello\x1b[0m\n",
        "+normal\n",
        "\\ No newline at end of file\n",
    );
    let store = InMemoryStore::new();
    let never_out =
        DiffCompressor.compress_with_recovery(git_never_literal, None, &RecoveryMethod::None);
    assert_eq!(never_out.output, git_never_literal);
    assert!(never_out.operations.is_empty());
    assert_eq!(never_out.recoverability, Recoverability::Lossless);

    let git_plain_never = concat!(
        "diff --git a/f b/f\n",
        "index 1111111..2222222 100644\n",
        "--- a/f\n",
        "+++ b/f\n",
        "@@ -1,2 +1,2 @@\n",
        " ctx\n",
        "-old\n",
        "+normal\n",
        "\\ No newline at end of file\n",
    );
    let git_plain_ws_none_always = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1,2 +1,2 @@\x1b[m\n",
        " ctx\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+normal\x1b[m\n",
        "\\ No newline at end of file\x1b[m\n",
    );
    for (stash, recovery) in [
        (None, RecoveryMethod::None),
        (Some(&store as &dyn StashStore), RecoveryMethod::Shell),
    ] {
        let out = DiffCompressor.compress_with_recovery(git_plain_ws_none_always, stash, &recovery);
        assert_eq!(out.operations, [DiffOperation::TerminalCleanup]);
        assert_eq!(out.recoverability, Recoverability::Lossless);
        assert!(out.stash_writes.is_empty());
        assert_eq!(out.output, git_plain_never);
    }

    // Any colored Git diff that retains residual SGR after outer framing
    // cleanup cannot distinguish custom `color.diff.*`, `--ws-error-highlight=*`,
    // or literal escapes inside file content. Stage 1 passes all of them
    // through verbatim intact (never deleting literal bytes and never emitting
    // a half-cleaned patch that `git apply` would write into the file):
    // - Default `git diff --color=always` vs `--ws-error-highlight=none` literal `\x1b[m\x1b[32mnew`
    // - `--ws-error-highlight=all` and trailing-whitespace `\x1b[m\x1b[41m `
    // - Custom `color.diff.new=normal` (`+\x1b[mnew\x1b[m`)
    // - Custom `color.diff.whitespace=blue` on whitespace-only addition (`\x1b[32m+\x1b[m\x1b[34m   \x1b[m`)
    // - Custom `color.diff.meta=normal` + `color.diff.frag=normal` with colored `-old`
    // - Colored Git diff containing literal mid-line SGR in file payload
    // - Multi-file patch mixing a delete-only file with an ambiguous file
    let git_ambiguous_pair = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1 +1 @@\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n",
    );
    let git_ambiguous_ws = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1,2 +1,2 @@\x1b[m\n",
        " \x1b[md1\x1b[m\n",
        "\x1b[31m-\x1b[m\x1b[31md2\x1b[m\n",
        "\x1b[32m+new \x1b[m\x1b[41m \x1b[m\n",
    );
    let git_color_new_normal = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1 +1 @@\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "+\x1b[mnew\x1b[m\n",
    );
    let git_color_ws_blue_only = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1 +1 @@\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+\x1b[m\x1b[34m   \x1b[m\n",
    );
    let git_color_meta_normal = concat!(
        "diff --git a/f b/f\x1b[m\n",
        "index 1111111..2222222 100644\x1b[m\n",
        "--- a/f\x1b[m\n",
        "+++ b/f\x1b[m\n",
        "@@ -1,2 +1 @@\x1b[m\n",
        " ctx\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
    );
    let git_colored_with_literal_sgr = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1,2 +1,2 @@\x1b[m\n",
        " ctx\x1b[m\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+red: \x1b[31mhello\x1b[0m\x1b[m\n",
    );
    let git_multifile_mixed = format!(
        concat!(
            "\x1b[1mdiff --git a/del.txt b/del.txt\x1b[m\n",
            "\x1b[1mindex 111..222 100644\x1b[m\n",
            "\x1b[1m--- a/del.txt\x1b[m\n",
            "\x1b[1m+++ b/del.txt\x1b[m\n",
            "\x1b[36m@@ -1 +0,0 @@\x1b[m\n",
            "\x1b[31m-gone\x1b[m\n",
            "{ambiguous}"
        ),
        ambiguous = git_ambiguous_pair
    );
    for case in [
        git_ambiguous_pair,
        git_ambiguous_ws,
        git_color_new_normal,
        git_color_ws_blue_only,
        git_color_meta_normal,
        git_colored_with_literal_sgr,
        git_multifile_mixed.as_str(),
    ] {
        for (stash, recovery) in [
            (None, RecoveryMethod::None),
            (Some(&store as &dyn StashStore), RecoveryMethod::Shell),
        ] {
            let out = DiffCompressor.compress_with_recovery(case, stash, &recovery);
            assert!(out.operations.is_empty());
            assert_eq!(out.recoverability, Recoverability::Lossless);
            assert!(out.stash_writes.is_empty());
            assert_eq!(out.output, case);
        }
    }

    // Producer 2 (GNU diffutils `diff -u --color=always` vs `--color=never`):
    // context lines are never wrapped by GNU diff, and `+` lines never receive
    // sign-split or `\x1b[41m` highlights, so trailing `\x1b[m` on context lines,
    // col-0 `\x1b[0m\x1b[32m` on `+` lines, and `\x1b[m\x1b[41m ` all stay intact.
    let gnu_never = concat!(
        "--- a.txt\t2026-12-04 03:00:00 +0000\n",
        "+++ b.txt\t2026-12-04 03:01:00 +0000\n",
        "@@ -1,2 +1,3 @@\n",
        " ctx\x1b[m\n",
        "-old\n",
        "+\x1b[0m\x1b[32mliteral-start\n",
        "+new \x1b[m\x1b[41m \n",
    );
    let gnu_always = concat!(
        "\x1b[1m--- a.txt\t2026-12-04 03:00:00 +0000\x1b[0m\n",
        "\x1b[1m+++ b.txt\t2026-12-04 03:01:00 +0000\x1b[0m\n",
        "\x1b[36m@@ -1,2 +1,3 @@\x1b[0m\n",
        " ctx\x1b[m\n",
        "\x1b[31m-old\x1b[0m\n",
        "\x1b[32m+\x1b[0m\x1b[32mliteral-start\x1b[0m\n",
        "\x1b[32m+new \x1b[m\x1b[41m \x1b[0m\n",
    );
    for (stash, recovery) in [
        (None, RecoveryMethod::None),
        (Some(&store as &dyn StashStore), RecoveryMethod::Shell),
    ] {
        let out = DiffCompressor.compress_with_recovery(gnu_always, stash, &recovery);
        assert_eq!(out.operations, [DiffOperation::TerminalCleanup]);
        assert_eq!(out.recoverability, Recoverability::Lossless);
        assert!(out.stash_writes.is_empty());
        assert_eq!(out.output, gnu_never);
    }

    let bsd_colored = "--- a\t2026-12-03 10:00:00\n\
        +++ b\t2026-12-03 10:01:00\n\
        @@ -1,2 +1,2 @@\n \
        a\n\
        \x1b[31m-b\n\
        \x1b[m\x1b[32m+c\n\
        \x1b[m";
    let bsd_out = DiffCompressor.compress_with_recovery(bsd_colored, None, &RecoveryMethod::None);
    assert_eq!(bsd_out.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(
        bsd_out.output,
        "--- a\t2026-12-03 10:00:00\n+++ b\t2026-12-03 10:01:00\n@@ -1,2 +1,2 @@\n a\n-b\n+c\n"
    );
}

#[test]
fn public_render_returns_none_on_ambiguous_colored_git_framing_and_preserves_unambiguous_literals()
{
    // 80-line file with 1 changed line: `--ws-error-highlight=none` on literal
    // `\x1b[m\x1b[32mnew` produces the exact same wire bytes as default
    // `git diff -U40 --color=always` on plain `new`. Public `render()` has no
    // Stash/recovery key, so it must return `None` rather than deleting bytes.
    let mut ambiguous_80 = String::from(
        "\x1b[1mdiff --git a/f.txt b/f.txt\x1b[m\n\
         \x1b[1mindex 1111111..2222222 100644\x1b[m\n\
         \x1b[1m--- a/f.txt\x1b[m\n\
         \x1b[1m+++ b/f.txt\x1b[m\n\
         \x1b[36m@@ -1,80 +1,80 @@\x1b[m\n",
    );
    for i in 1..=39 {
        let _ = writeln!(ambiguous_80, " line_{i:02}_{}\x1b[m", "c".repeat(75));
    }
    ambiguous_80.push_str("\x1b[31m-old\x1b[m\n\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n");
    for i in 41..=80 {
        let _ = writeln!(ambiguous_80, " line_{i:02}_{}\x1b[m", "c".repeat(75));
    }
    assert!(
        vcs::diff::render(&ambiguous_80).is_none(),
        "public render() must not silently strip ambiguous Git framing without Stash"
    );
    // Recoverable Stage 2 still compresses it with the untouched original stashed.
    let store = InMemoryStore::new();
    let stage2 = DiffCompressor.compress(&ambiguous_80, Some(&store));
    assert_eq!(
        stage2.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert_eq!(stage2.recoverability, Recoverability::Retrievable);
    assert_eq!(
        store.retrieve(&stage2.stash_writes[0].key).unwrap(),
        Some(ambiguous_80.clone())
    );

    // Custom `color.diff.new=normal` (`+\x1b[mnew\x1b[m`),
    // `color.diff.whitespace=blue` (`\x1b[32m+\x1b[m\x1b[34m   \x1b[m`),
    // CRLF/trailing-whitespace highlight (`\x1b[m\x1b[41m   \r\x1b[m`), and
    // `--ws-error-highlight=all` (` \x1b[m...` / `\x1b[31m-\x1b[m\x1b[31m...`)
    // all retain unexplained SGR even after Stage 2's uniform `+` sign-split
    // cleanup, so `render()` returns `None` AND Stage 2 passes the raw diff
    // through unchanged with zero Stash writes instead of emitting broken or
    // file-corrupting patches.
    let color_new_normal_80 =
        ambiguous_80.replace("\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n", "+\x1b[mnew\x1b[m\n");
    let color_ws_blue_80 = ambiguous_80.replace(
        "\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n",
        "\x1b[32m+\x1b[m\x1b[34m   \x1b[m\n",
    );
    let crlf_ws_80 = ambiguous_80.replace(
        "\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n",
        "\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\x1b[41m   \r\x1b[m\n",
    );
    let mut ws_all_80 = String::from(
        "\x1b[1mdiff --git a/w.txt b/w.txt\x1b[m\n\
         \x1b[1mindex 1111111..2222222 100644\x1b[m\n\
         \x1b[1m--- a/w.txt\x1b[m\n\
         \x1b[1m+++ b/w.txt\x1b[m\n\
         \x1b[36m@@ -1,60 +1,60 @@\x1b[m\n",
    );
    for i in 1..=29 {
        let _ = writeln!(ws_all_80, " \x1b[mline_{i:02}\x1b[m");
    }
    ws_all_80.push_str(
        "\x1b[31m-\x1b[m\x1b[31mold\x1b[m\n\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\x1b[41m  \x1b[m\n",
    );
    for i in 31..=60 {
        let _ = writeln!(ws_all_80, " \x1b[mline_{i:02}\x1b[m");
    }
    for case in [
        color_new_normal_80.as_str(),
        color_ws_blue_80.as_str(),
        crlf_ws_80.as_str(),
        ws_all_80.as_str(),
    ] {
        assert!(vcs::diff::render(case).is_none());
        let stage2_blocked = DiffCompressor.compress(case, Some(&store));
        assert!(stage2_blocked.operations.is_empty());
        assert_eq!(stage2_blocked.recoverability, Recoverability::Lossless);
        assert!(stage2_blocked.stash_writes.is_empty());
        assert_eq!(stage2_blocked.output, case);
    }

    // Control: uncolored CRLF + trailing whitespace (`--color=never`) still
    // crops cleanly via Stage 2 and `render()` while retaining `\r\n` verbatim.
    let mut uncolored_crlf_80 = String::from(
        "diff --git a/c.txt b/c.txt\n\
         index 1111111..2222222 100644\n\
         --- a/c.txt\n\
         +++ b/c.txt\n\
         @@ -1,80 +1,80 @@\n",
    );
    for i in 1..=39 {
        let _ = write!(uncolored_crlf_80, " line_{i:02}_{}\r\n", "c".repeat(75));
    }
    uncolored_crlf_80.push_str("-old\r\n+new   \r\n");
    for i in 41..=80 {
        let _ = write!(uncolored_crlf_80, " line_{i:02}_{}\r\n", "c".repeat(75));
    }
    let crlf_s2 = DiffCompressor.compress(&uncolored_crlf_80, Some(&store));
    assert_eq!(crlf_s2.operations, [DiffOperation::Reduction]);
    assert!(crlf_s2.output.contains("+new   \r\n"));

    // Unambiguous colored Git (`--ws-error-highlight=none`, zero residual SGR),
    // uncolored Git (`--color=never`) containing literal SGR, and colored GNU
    // `diff -u` containing literal SGR still crop cleanly via `render()`.
    let unambiguous_80 =
        ambiguous_80.replace("\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n", "\x1b[32m+new\x1b[m\n");
    let git_view = vcs::diff::render(&unambiguous_80)
        .expect("unambiguous colored Git diff must still crop via render()");
    assert!(git_view.contains("+new\n"));
    assert!(!git_view.contains('\x1b'));

    let mut uncolored_literal_80 = String::from(
        "diff --git a/f.txt b/f.txt\n\
         index 1111111..2222222 100644\n\
         --- a/f.txt\n\
         +++ b/f.txt\n\
         @@ -1,80 +1,80 @@\n",
    );
    for i in 1..=39 {
        let _ = writeln!(uncolored_literal_80, " line_{i:02}\x1b[m");
    }
    uncolored_literal_80.push_str("-old\n+red: \x1b[31mhello\x1b[0m\n");
    for i in 41..=80 {
        let _ = writeln!(uncolored_literal_80, " line_{i:02}");
    }
    let uncolored_view = vcs::diff::render(&uncolored_literal_80)
        .expect("uncolored Git diff with literal SGR must still crop via render()");
    assert!(uncolored_view.contains(" line_39\x1b[m\n"));
    assert!(uncolored_view.contains("+red: \x1b[31mhello\x1b[0m\n"));

    let mut gnu_80 = String::from(
        "\x1b[1m--- a.txt\t2026-12-04 03:00:00 +0000\x1b[0m\n\
         \x1b[1m+++ b.txt\t2026-12-04 03:01:00 +0000\x1b[0m\n\
         \x1b[36m@@ -1,80 +1,80 @@\x1b[0m\n",
    );
    for i in 1..=39 {
        let _ = writeln!(gnu_80, " line_{i:02}\x1b[m");
    }
    gnu_80.push_str("\x1b[31m-old\x1b[0m\n\x1b[32m+\x1b[0m\x1b[32mnew\x1b[0m\n");
    for i in 41..=80 {
        let _ = writeln!(gnu_80, " line_{i:02}");
    }
    let gnu_view = vcs::diff::render(&gnu_80)
        .expect("colored GNU diff must still crop via render() with literals preserved");
    assert!(gnu_view.contains(" line_39\x1b[m\n"));
    assert!(gnu_view.contains("+\x1b[0m\x1b[32mnew\n"));
}

#[test]
fn commit_message_stat_like_literal_sgr_is_preserved_while_real_colored_stat_cleans() {
    // Uncolored `git show --no-color` whose commit message contains a literal
    // stat-like line with ANSI escape bytes must stay untouched verbatim.
    let uncolored_with_stat_prose = concat!(
        "commit 1111111111111111111111111111111111111111\n",
        "Author: Alice <alice@example.com>\n",
        "Date:   Thu Dec 3 14:00:00 2026 +0800\n",
        "\n",
        "    docs: quote stat fixture\n",
        "\n",
        "    sample | 2 \x1b[32m++\x1b[m\n",
        "\n",
        "diff --git a/f.txt b/f.txt\n",
        "index 1111111..2222222 100644\n",
        "--- a/f.txt\n",
        "+++ b/f.txt\n",
        "@@ -1 +1 @@\n",
        "-old\n",
        "+new\n",
    );
    let out = DiffCompressor.compress_with_recovery(
        uncolored_with_stat_prose,
        None,
        &RecoveryMethod::None,
    );
    assert!(out.operations.is_empty());
    assert_eq!(out.output, uncolored_with_stat_prose);

    // Colored `git show --color=always --stat --summary -p` strips ANSI from
    // real trailing `--stat` rows (even when followed by `--summary` lines like
    // `create mode` / `delete mode`) while preserving 4-space-indented prose.
    let colored_stat = concat!(
        "\x1b[33mcommit 1111111111111111111111111111111111111111\x1b[m\n",
        "Author: Alice <alice@example.com>\n",
        "Date:   Thu Dec 3 14:00:00 2026 +0800\n",
        "\n",
        "    docs: quote stat fixture\n",
        "\n",
        "    sample | 2 \x1b[32m++\x1b[m\n",
        "---\n",
        " f.txt | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n",
        " del.txt | 1 \x1b[31m-\x1b[m\n",
        " 2 files changed, 1 insertion(+), 2 deletions(-)\n",
        " delete mode 100644 del.txt\n",
        "\n",
        "\x1b[1mdiff --git a/f.txt b/f.txt\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f.txt\x1b[m\n",
        "\x1b[1m+++ b/f.txt\x1b[m\n",
        "\x1b[36m@@ -1 +1 @@\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+new\x1b[m\n",
    );
    let colored_out =
        DiffCompressor.compress_with_recovery(colored_stat, None, &RecoveryMethod::None);
    assert_eq!(colored_out.operations, [DiffOperation::TerminalCleanup]);
    assert!(
        colored_out
            .output
            .contains("    sample | 2 \x1b[32m++\x1b[m\n"),
        "indented commit message prose must stay untouched"
    );
    assert!(
        colored_out.output.contains(" f.txt | 2 +-\n"),
        "real trailing --stat histogram must be cleaned"
    );
    assert!(
        colored_out.output.contains(" del.txt | 1 -\n"),
        "all stat rows above --summary detail lines must be cleaned"
    );
    assert!(colored_out.output.contains(" delete mode 100644 del.txt\n"));

    // `git format-patch` does not indent commit messages and omits a generated
    // `---` under `--no-stat`, so a literal `---` + quoted colored diffstat is
    // wire-identical to a generated stat under `--color=always`. Both `--color=never`
    // and colored `--no-stat --ws-error-highlight=none` (with the quote either
    // adjacent to `---` or separated from it by prose) must preserve the quoted
    // commit message bytes verbatim.
    let fp_no_stat_never = concat!(
        "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
        "From: Alice <alice@example.com>\n",
        "Date: Fri, 4 Dec 2026 11:00:00 +0800\n",
        "Subject: [PATCH] quote colored stat in commit message\n",
        "\n",
        " f | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n",
        " 1 file changed, 1 insertion(+), 1 deletion(-)\n",
        "\n",
        "diff --git a/f b/f\n",
        "index 1111111..2222222 100644\n",
        "--- a/f\n",
        "+++ b/f\n",
        "@@ -1 +1 @@\n",
        "-old\n",
        "+new\n",
        "-- \n",
        "2.54.0 (Apple Git-157)\n",
        "\n",
    );
    let fp_no_stat_out =
        DiffCompressor.compress_with_recovery(fp_no_stat_never, None, &RecoveryMethod::None);
    assert!(fp_no_stat_out.operations.is_empty());
    assert_eq!(fp_no_stat_out.output, fp_no_stat_never);

    let fp_no_stat_colored_adjacent = concat!(
        "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
        "From: Alice <alice@example.com>\n",
        "Date: Fri, 4 Dec 2026 11:00:00 +0800\n",
        "Subject: [PATCH] quote colored stat adjacent to ---\n",
        "\n",
        "---\n",
        " f | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n",
        " 1 file changed, 1 insertion(+), 1 deletion(-)\n",
        "\n",
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1 +1 @@\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+new\x1b[m\n",
        "-- \n",
        "2.54.0 (Apple Git-157)\n",
        "\n",
    );
    let fp_no_stat_colored_prose = fp_no_stat_colored_adjacent.replace(
        "---\n f | 2",
        "---\nExplanatory prose before quoted stat.\n\n f | 2",
    );
    for case in [
        fp_no_stat_colored_adjacent,
        fp_no_stat_colored_prose.as_str(),
    ] {
        let res = DiffCompressor.compress_with_recovery(case, None, &RecoveryMethod::None);
        assert_eq!(res.operations, [DiffOperation::TerminalCleanup]);
        assert_eq!(res.recoverability, Recoverability::Lossless);
        assert!(res.stash_writes.is_empty());
        assert!(
            res.output
                .contains(" f | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n"),
            "quoted stat row in format-patch message must stay byte-for-byte intact"
        );
        assert!(res.output.contains("diff --git a/f b/f\n"));
        assert!(res.output.contains("-old\n+new\n"));
    }

    // Default `git format-patch --stdout --color=always` with croppable context
    // cleans and crops the diff hunks in Stage 2 while keeping the mbox preamble
    // verbatim.
    let format_patch_default = format!(
        concat!(
            "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
            "From: Alice <alice@example.com>\n",
            "Date: Fri, 4 Dec 2026 11:00:00 +0800\n",
            "Subject: [PATCH] default colored format-patch\n",
            "\n",
            "---\n",
            " src/lib.rs | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n",
            " 1 file changed, 1 insertion(+), 1 deletion(-)\n",
            " create mode 100644 src/new.rs\n",
            "\n",
            "{diff}",
            "-- \n",
            "2.54.0 (Apple Git-157)\n",
            "\n",
        ),
        diff = large_colored_git_diff(80)
    );
    let store = InMemoryStore::new();
    let fp_s2 = DiffCompressor.compress(&format_patch_default, Some(&store));
    assert_eq!(
        fp_s2.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert_eq!(fp_s2.recoverability, Recoverability::Retrievable);
    assert!(
        fp_s2
            .output
            .contains(" src/lib.rs | 2 \x1b[32m+\x1b[m\x1b[31m-\x1b[m\n")
    );
    assert!(fp_s2.output.contains(" create mode 100644 src/new.rs\n"));
    let diff_part = fp_s2
        .output
        .split_once("diff --git ")
        .expect("cropped diff section must remain present")
        .1;
    assert!(!diff_part.contains('\x1b'));
}

#[test]
fn truncated_final_git_preamble_or_binary_summary_fails_open() {
    let first_commit = format!(
        "\x1b[33mcommit 1111111111111111111111111111111111111111\x1b[m\n\
         Author: Alice <alice@example.com>\n\
         Date:   Thu Dec 3 14:00:00 2026 +0800\n\n\
             feat: complete commit\n\n{}",
        colored_git_diff(80)
    );
    let truncated_second_date = format!(
        "{first_commit}\n\
         \x1b[33mcommit 2222222222222222222222222222222222222222\x1b[m\n\
         Author: Bob <bob@example.com>\n\
         Date:   Thu Dec 3"
    );
    let truncated_binary = format!(
        "{GIT_HEAD}{}diff --git a/image.png b/image.png\nBinary files a/ima",
        croppable_hunk(80)
    );
    let truncated_meta = format!(
        "{GIT_HEAD}{}diff --git a/empty b/empty\nnew file mode 100644",
        croppable_hunk(80)
    );

    let store = InMemoryStore::new();
    for case in [truncated_second_date, truncated_binary, truncated_meta] {
        let out = DiffCompressor.compress(&case, Some(&store));
        assert_eq!(out.output, case, "truncated input must fail open");
        assert!(out.operations.is_empty());
        assert!(out.stash_writes.is_empty());
    }
    assert_eq!(store.len(), 0);
}

#[test]
fn combined_all_paths_and_suppress_blank_empty_and_format_patch_variants_work() {
    // `--combined-all-paths` emits one `--- ` line per parent.
    let combined_all_paths = concat!(
        "\x1b[1mdiff --cc docs/BUILDING.md\x1b[m\n",
        "\x1b[1mindex 86efacdd6,a0ec95a5a..c2a9b5440\x1b[m\n",
        "\x1b[1m--- a/docs/BUILDING.md\x1b[m\n",
        "\x1b[1m--- a/docs/BUILDING.md\x1b[m\n",
        "\x1b[1m+++ b/docs/BUILDING.md\x1b[m\n",
        "\x1b[36m@@@ -1,2 -1,2 +1,2 @@@\x1b[m\n",
        "  top\x1b[m\n",
        "\x1b[31m -old2\x1b[m\n",
        "\x1b[32m +new2\x1b[m\n",
    );
    let out =
        DiffCompressor.compress_with_recovery(combined_all_paths, None, &RecoveryMethod::None);
    assert_eq!(out.operations, [DiffOperation::TerminalCleanup]);
    assert!(!out.output.contains('\x1b'));
    assert_eq!(out.output.matches("--- a/docs/BUILDING.md\n").count(), 2);

    // `git -c diff.suppressBlankEmpty=true` emits bare `\n` for blank context lines.
    let mut blank_ctx = String::from(GIT_HEAD);
    blank_ctx.push_str("@@ -1,12 +1,12 @@ fn blank_ctx()\n");
    for _ in 0..5 {
        let _ = writeln!(blank_ctx, " {}", "x".repeat(80));
        blank_ctx.push('\n');
    }
    blank_ctx.push_str("-old\n+new\n tail\n");
    let view = vcs::diff::render(&blank_ctx).expect("suppressBlankEmpty hunk must crop");
    assert!(view.contains("@@ -9,4 +9,4 @@ fn blank_ctx()\n"));
    assert!(view.contains("-old\n+new\n tail\n"));

    // Inline `git format-patch --to --cc --base` preserves headers and base-commit trailer.
    let format_patch_base = format!(
        concat!(
            "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
            "From: Alice <alice@example.com>\n",
            "Date: Thu, 3 Dec 2026 11:00:34 +0800\n",
            "Subject: [PATCH] add base-commit coverage\n",
            "To: dev@example.test\n",
            "Cc: cc@example.test\n",
            "\n",
            "Body.\n",
            "---\n",
            "\n",
            "{head}{hunk}",
            "\n",
            "base-commit: 602ce2ac4fad8a723b22f8039154f9dd7a46918a\n",
            "-- \n",
            "2.54.0 (Apple Git-157)\n",
            "\n",
        ),
        head = GIT_HEAD,
        hunk = croppable_hunk(80),
    );
    let view = vcs::diff::render(&format_patch_base)
        .expect("inline format-patch with --to/--cc/--base must crop");
    assert!(view.contains("To: dev@example.test\n"));
    assert!(view.contains("base-commit: 602ce2ac4fad8a723b22f8039154f9dd7a46918a\n"));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));

    // `--base=HEAD^ --no-signature` omits `-- \n<version>\n` and still parses.
    let format_patch_base_no_sig = format!(
        concat!(
            "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
            "From: Alice <alice@example.com>\n",
            "Date: Thu, 3 Dec 2026 11:00:34 +0800\n",
            "Subject: [PATCH] base without signature\n",
            "\n",
            "{head}{hunk}",
            "\n",
            "base-commit: 602ce2ac4fad8a723b22f8039154f9dd7a46918a\n",
            "\n",
        ),
        head = GIT_HEAD,
        hunk = croppable_hunk(80),
    );
    let view = vcs::diff::render(&format_patch_base_no_sig)
        .expect("inline format-patch with --base --no-signature must crop");
    assert!(view.contains("base-commit: 602ce2ac4fad8a723b22f8039154f9dd7a46918a\n"));

    // Custom free-form `--signature` values (even starting with `major.minor`)
    // fail open instead of masquerading as a standard Git version footer.
    for custom_sig in ["2026 Patch Team", "1.2 internal release team"] {
        let format_patch_custom_sig = format!(
            concat!(
                "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
                "From: Alice <alice@example.com>\n",
                "Date: Thu, 3 Dec 2026 11:00:34 +0800\n",
                "Subject: [PATCH] custom signature\n",
                "\n",
                "{head}{hunk}",
                "-- \n",
                "{sig}\n",
                "\n",
            ),
            head = GIT_HEAD,
            hunk = croppable_hunk(80),
            sig = custom_sig,
        );
        assert!(
            vcs::diff::render(&format_patch_custom_sig).is_none(),
            "free-form signature {custom_sig:?} must fail open"
        );
    }
}

#[test]
fn unterminated_colored_hunks_stay_strict_without_stash_and_preserve_eof_tail_in_stage2() {
    let store = InMemoryStore::new();

    // Diff truncated right after the internal sign-split reset
    // (`\x1b[32m+\x1b[m`, missing `\x1b[32mnew\x1b[m\n`) fails open unchanged
    // across Stage 1, `render()`, and Stage 2.
    let truncated_after_sign_split = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 111..222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1 +1 @@\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+\x1b[m",
    );
    assert!(vcs::diff::render(truncated_after_sign_split).is_none());
    let out = DiffCompressor.compress(truncated_after_sign_split, Some(&store));
    assert_eq!(out.output, truncated_after_sign_split);
    assert!(out.operations.is_empty());

    // Host-trimmed colored diff (final `\n` stripped): Stage 1 (`RecoveryMethod::None`
    // or `stash = None`) and `render()` stay strict and fail open, while retrievable
    // Stage 2 cleans every line including the complete colored EOF line (zero residual
    // SGR), crops context, omits `[End diff]`, and stashes the untouched original.
    let colored = large_colored_git_diff(80);
    let trimmed_colored = colored.trim_end_matches('\n');
    assert!(vcs::diff::render(trimmed_colored).is_none());
    let out_stage1 =
        DiffCompressor.compress_with_recovery(trimmed_colored, None, &RecoveryMethod::None);
    assert_eq!(out_stage1.output, trimmed_colored);
    assert!(out_stage1.operations.is_empty());

    let out_trimmed = DiffCompressor.compress(trimmed_colored, Some(&store));
    assert_eq!(
        out_trimmed.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert_eq!(out_trimmed.recoverability, Recoverability::Retrievable);
    assert_eq!(out_trimmed.stash_writes.len(), 1);
    assert!(out_trimmed.lossless_fallback.is_none());
    assert!(!out_trimmed.output.contains("[End diff]"));
    assert!(!out_trimmed.output.contains('\x1b'));
    assert!(out_trimmed.output.ends_with("\n tail_line"));
    assert!(out_trimmed.output.contains("@@ -79,4 +79,4 @@ fn demo()\n"));
    assert!(out_trimmed.output.contains("-old_value\n+new_value\n"));
    assert_eq!(
        store.retrieve(&out_trimmed.stash_writes[0].key).unwrap(),
        Some(trimmed_colored.to_owned())
    );

    let truncated_combined = concat!(
        "\x1b[1mdiff --cc a.rs\x1b[m\n",
        "\x1b[1mindex 111,222..333\x1b[m\n",
        "\x1b[1m--- a/a.rs\x1b[m\n",
        "\x1b[1m+++ b/a.rs\x1b[m\n",
        "\x1b[36m@@@ -1,2 -1,2 +1,2 @@@\x1b[m\n",
        "  keep\x1b[m\n",
        "\x1b[31m -old\x1b[m\n",
        "\x1b[32m +\x1b[m",
    );
    let out_combined = DiffCompressor.compress(truncated_combined, Some(&store));
    assert_eq!(out_combined.output, truncated_combined);
    assert!(out_combined.operations.is_empty());
    assert_eq!(store.len(), 1);

    // Inline `git format-patch` where every hunk ended with `\n` and only the
    // trailing validated footer had its final `\n\n` trimmed still crops cleanly.
    let fp = format!(
        concat!(
            "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
            "From: Alice <alice@example.com>\n",
            "Date: Thu, 3 Dec 2026 11:00:34 +0800\n",
            "Subject: [PATCH] host-trimmed footer\n",
            "\n",
            "{head}{hunk}",
            "\n",
            "base-commit: 602ce2ac4fad8a723b22f8039154f9dd7a46918a\n",
            "-- \n",
            "2.43.0",
        ),
        head = GIT_HEAD,
        hunk = croppable_hunk(80),
    );
    let fp_view = vcs::diff::render(&fp).expect("host-trimmed format-patch footer must crop");
    assert!(fp_view.contains("base-commit: 602ce2ac4fad8a723b22f8039154f9dd7a46918a\n"));

    let fp_base_only = format!(
        concat!(
            "From 96077b1b9ced27d540078e3467fc21b3b23968e8 Mon Sep 17 00:00:00 2001\n",
            "From: Alice <alice@example.com>\n",
            "Date: Thu, 3 Dec 2026 11:00:34 +0800\n",
            "Subject: [PATCH] host-trimmed base-only footer\n",
            "\n",
            "{head}{hunk}",
            "\n",
            "base-commit: 602ce2ac4fad8a723b22f8039154f9dd7a46918a",
        ),
        head = GIT_HEAD,
        hunk = croppable_hunk(80),
    );
    assert!(vcs::diff::render(&fp_base_only).is_some());

    // Truncated base-commit SHA or truncated version still fails open.
    assert!(vcs::diff::render(&fp_base_only[..fp_base_only.len() - 5]).is_none());
    assert!(vcs::diff::render(&fp[..fp.len() - 4]).is_none());
}

#[test]
fn host_trimmed_plain_and_colored_diffs_preserve_coordinates_contiguous_tail_and_residual_guards() {
    let store = InMemoryStore::new();

    // 1. Plain uncolored diff with 65 leading context lines and 8 trailing
    //    context lines, final `\n` stripped: leading context crops to 2, while
    //    the trailing suffix after the last change stays contiguous (no
    //    change-less orphan hunk) and omits `[End diff]`.
    let mut plain_long_tail = String::from(GIT_HEAD);
    plain_long_tail.push_str("@@ -1,74 +1,74 @@ fn demo()\n");
    for i in 1..=65 {
        let _ = writeln!(plain_long_tail, " lead_{i:02}_{}", "x".repeat(100));
    }
    plain_long_tail.push_str("-old_value\n+new_value\n");
    for i in 1..=7 {
        let _ = writeln!(plain_long_tail, " trail_{i:02}");
    }
    plain_long_tail.push_str(" trail_08_cut");
    assert!(vcs::diff::render(&plain_long_tail).is_none());
    let plain_out = DiffCompressor.compress(&plain_long_tail, Some(&store));
    assert_eq!(plain_out.operations, [DiffOperation::Reduction]);
    assert_eq!(plain_out.recoverability, Recoverability::Retrievable);
    assert!(!plain_out.output.contains("[End diff]"));
    assert_eq!(
        plain_out.output.matches("@@ -").count(),
        1,
        "must not emit a change-less orphan trailing hunk"
    );
    assert!(plain_out.output.contains("@@ -64,11 +64,11 @@ fn demo()\n"));
    assert!(plain_out.output.ends_with(" trail_07\n trail_08_cut"));
    assert!(!plain_out.output.contains("lead_01_"));

    // 2. Colored Git diff whose unterminated EOF line is a complete colored
    //    added (`+`) line: Stage 2 cleans every line including the EOF line
    //    (zero residual ESC), preserves exact hunk coordinates, omits
    //    `[End diff]`, and stashes the untouched original.
    let mut colored_plus_eof = String::from(
        "\x1b[1mdiff --git a/src/lib.rs b/src/lib.rs\x1b[m\n\
         \x1b[1mindex 1234567..89abcde 100644\x1b[m\n\
         \x1b[1m--- a/src/lib.rs\x1b[m\n\
         \x1b[1m+++ b/src/lib.rs\x1b[m\n\
         \x1b[36m@@ -1,65 +1,66 @@\x1b[m\n",
    );
    for i in 1..=65 {
        let _ = writeln!(colored_plus_eof, " ctx_{i:02}_{}\x1b[m", "c".repeat(100));
    }
    colored_plus_eof.push_str("\x1b[32m+\x1b[m\x1b[32mfinal_added\x1b[m");
    let plus_out = DiffCompressor.compress(&colored_plus_eof, Some(&store));
    assert_eq!(
        plus_out.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert!(!plus_out.output.contains("[End diff]"));
    assert!(!plus_out.output.contains('\x1b'));
    assert!(
        plus_out.output.contains("@@ -64,2 +64,3 @@\n"),
        "colored `+` EOF line must advance only new_count: {}",
        plus_out.output
    );
    assert!(plus_out.output.contains(" ctx_64_"));
    assert!(plus_out.output.contains(" ctx_65_"));
    assert!(plus_out.output.ends_with("\n+final_added"));

    // 3. Large colored diff truncated right after internal sign-split reset
    //    `\x1b[32m+\x1b[m` (or mid-line without closing `\x1b[m`, or empty
    //    second segment `\x1b[32m+\x1b[m\x1b[32m\x1b[m`): fails open unchanged
    //    across `render()`, Stage 1, AND Stage 2 with zero Stash writes.
    let mut large_prefix = String::from(
        "\x1b[1mdiff --git a/src/lib.rs b/src/lib.rs\x1b[m\n\
         \x1b[1mindex 1234567..89abcde 100644\x1b[m\n\
         \x1b[1m--- a/src/lib.rs\x1b[m\n\
         \x1b[1m+++ b/src/lib.rs\x1b[m\n\
         \x1b[36m@@ -1,11 +1,11 @@\x1b[m\n",
    );
    for i in 1..=10 {
        let _ = writeln!(large_prefix, " ctx_{i:02}_{}\x1b[m", "c".repeat(50));
    }
    large_prefix.push_str("\x1b[31m-old_val\x1b[m\n");
    for bad_tail in [
        "\x1b[32m+\x1b[m",
        "\x1b[32m+\x1b[m\x1b[32m\x1b[m",
        "\x1b[32m+\x1b[m\x1b[32mcut_mid_line",
    ] {
        let case = format!("{large_prefix}{bad_tail}");
        assert!(vcs::diff::render(&case).is_none());
        let s1 = DiffCompressor.compress_with_recovery(&case, None, &RecoveryMethod::None);
        assert_eq!(s1.output, case);
        assert!(s1.operations.is_empty());
        let s2 = DiffCompressor.compress(&case, Some(&store));
        assert_eq!(
            s2.output, case,
            "truncated colored tail {bad_tail:?} must fail open"
        );
        assert!(s2.operations.is_empty());
        assert!(s2.stash_writes.is_empty());
    }

    // 4. Delete-only / unambiguous colored diff without croppable context (`-U3`)
    //    and host-trimmed `\n` cleans cleanly via Stage 2 cleanup-only with zero ESC.
    let mut del_only_u3 = String::from(
        "\x1b[1mdiff --git a/old.rs b/old.rs\x1b[m\n\
         \x1b[1mdeleted file mode 100644\x1b[m\n\
         \x1b[1mindex 1234567..0000000\x1b[m\n\
         \x1b[1m--- a/old.rs\x1b[m\n\
         \x1b[1m+++ /dev/null\x1b[m\n\
         \x1b[36m@@ -1,25 +0,0 @@\x1b[m\n",
    );
    for i in 1..=24 {
        let _ = writeln!(del_only_u3, "\x1b[31m-fn removed_{i}() {{}}\x1b[m");
    }
    del_only_u3.push_str("\x1b[31m-fn removed_25() {}\x1b[m");
    let del_s1 = DiffCompressor.compress_with_recovery(&del_only_u3, None, &RecoveryMethod::None);
    assert_eq!(del_s1.output, del_only_u3);
    assert!(del_s1.operations.is_empty());
    let del_s2 = DiffCompressor.compress(&del_only_u3, Some(&store));
    assert_eq!(del_s2.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(del_s2.recoverability, Recoverability::Retrievable);
    assert!(!del_s2.output.contains('\x1b'));
    assert!(
        del_s2
            .output
            .ends_with("-fn removed_24() {}\n-fn removed_25() {}")
    );

    // 5. Colored combined diff (`diff --cc`, 40 lines) with host-trimmed `\n`:
    //    Stage 1 fails open; Stage 2 cleans cleanly with zero ESC, while
    //    truncation after `\x1b[32m +\x1b[m` fails open even on a large diff.
    let mut combined_40 = String::from(
        "\x1b[1mdiff --cc a.rs\x1b[m\n\
         \x1b[1mindex 111,222..333\x1b[m\n\
         \x1b[1m--- a/a.rs\x1b[m\n\
         \x1b[1m+++ b/a.rs\x1b[m\n\
         \x1b[36m@@@ -1,39 -1,39 +1,39 @@@\x1b[m\n",
    );
    for i in 1..=20 {
        let _ = writeln!(combined_40, "  keep_{i:02}\x1b[m");
    }
    for i in 1..=18 {
        let _ = writeln!(combined_40, "\x1b[31m -old_{i:02}\x1b[m");
        let _ = writeln!(combined_40, "\x1b[32m +new_{i:02}\x1b[m");
    }
    let combined_trunc = format!("{combined_40}\x1b[31m -old_last\x1b[m\n\x1b[32m +\x1b[m");
    combined_40.push_str("\x1b[31m -old_last\x1b[m\n\x1b[32m +new_tail\x1b[m");
    let comb_s1 = DiffCompressor.compress_with_recovery(&combined_40, None, &RecoveryMethod::None);
    assert_eq!(comb_s1.output, combined_40);
    assert!(comb_s1.operations.is_empty());
    let comb_s2 = DiffCompressor.compress(&combined_40, Some(&store));
    assert_eq!(comb_s2.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(comb_s2.recoverability, Recoverability::Retrievable);
    assert!(!comb_s2.output.contains('\x1b'));
    assert!(comb_s2.output.ends_with(" -old_last\n +new_tail"));
    let comb_trunc_res = DiffCompressor.compress(&combined_trunc, Some(&store));
    assert_eq!(comb_trunc_res.output, combined_trunc);
    assert!(comb_trunc_res.operations.is_empty());

    // 6. Colored bare unified diff (`diff -u --color=always`) with host-trimmed
    //    `\n`: Stage 1 stays strict, Stage 2 cleans and crops cleanly when the
    //    colored EOF line closes with `\x1b[0m`, while an unclosed colored EOF
    //    line (or uncolored-header diff with an unclosed leading-SGR EOF line)
    //    fails open unchanged.
    let mut bare_colored = String::from(
        "\x1b[1m--- a.txt\t2026-12-08 10:00:00\x1b[0m\n\
         \x1b[1m+++ b.txt\t2026-12-08 10:01:00\x1b[0m\n\
         \x1b[36m@@ -1,65 +1,66 @@\x1b[0m\n",
    );
    for i in 1..=65 {
        let _ = writeln!(bare_colored, " bare_ctx_{i:02}_{}", "b".repeat(100));
    }
    let bare_unclosed = format!("{bare_colored}\x1b[32m+bare_cut_mid_line");
    bare_colored.push_str("\x1b[32m+bare_final_added\x1b[0m");
    assert!(vcs::diff::render(&bare_colored).is_none());
    let bare_s1 = DiffCompressor.compress_with_recovery(&bare_colored, None, &RecoveryMethod::None);
    assert_eq!(bare_s1.output, bare_colored);
    assert!(bare_s1.operations.is_empty());
    let bare_s2 = DiffCompressor.compress(&bare_colored, Some(&store));
    assert_eq!(
        bare_s2.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert!(!bare_s2.output.contains("[End diff]"));
    assert!(!bare_s2.output.contains('\x1b'));
    assert!(bare_s2.output.ends_with("\n+bare_final_added"));

    let mut plain_hdr_unclosed_sgr_eof = String::from(GIT_HEAD);
    plain_hdr_unclosed_sgr_eof.push_str("@@ -1,10 +1,11 @@\n");
    for i in 1..=10 {
        let _ = writeln!(
            plain_hdr_unclosed_sgr_eof,
            " plain_ctx_{i:02}_{}",
            "p".repeat(50)
        );
    }
    plain_hdr_unclosed_sgr_eof.push_str("\x1b[32m+unclosed_on_plain_header");

    // 7. Residual-SGR guards remain intact for host-trimmed diffs: custom
    //    `color.diff.new=normal` (both preceding and sole EOF `+` line),
    //    preceding CRLF whitespace highlight, mid-hunk count mismatch, unclosed
    //    colored EOF lines, and broken leading escape sequence all fail open.
    let custom_eof_only = colored_plus_eof.replace(
        "\x1b[32m+\x1b[m\x1b[32mfinal_added\x1b[m",
        "+\x1b[mfinal_added\x1b[m",
    );
    let custom_preceding = colored_git_diff(80)
        .replace(
            "\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\n",
            "+\x1b[mnew_value\x1b[m\n",
        )
        .trim_end_matches('\n')
        .to_owned();
    let crlf_ws_preceding = colored_git_diff(80)
        .replace(
            "\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\n",
            "\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\x1b[41m   \r\x1b[m\n",
        )
        .trim_end_matches('\n')
        .to_owned();
    let broken_csi_eof =
        colored_plus_eof.replace("\x1b[32m+\x1b[m\x1b[32mfinal_added\x1b[m", "\x1b[32");
    let mid_hunk_cut = format!("{GIT_HEAD}@@ -1,12 +1,12 @@\n c1\n c2\n-old\n+new");

    let store_before = store.len();
    for blocked in [
        bare_unclosed,
        plain_hdr_unclosed_sgr_eof,
        custom_eof_only,
        custom_preceding,
        crlf_ws_preceding,
        broken_csi_eof,
        mid_hunk_cut,
    ] {
        let res = DiffCompressor.compress(&blocked, Some(&store));
        assert_eq!(
            res.output, blocked,
            "ambiguous/incomplete diff must fail open"
        );
        assert!(res.operations.is_empty());
        assert!(res.stash_writes.is_empty());
    }
    assert_eq!(store.len(), store_before);
}

fn synthetic_new_file_section(path: &str, lines: &[String]) -> String {
    let mut out = format!(
        "diff --git a/{path} b/{path}\n\
         new file mode 100644\n\
         index 0000000..1234567\n\
         --- /dev/null\n\
         +++ b/{path}\n\
         @@ -0,0 +1,{} @@\n",
        lines.len()
    );
    for line in lines {
        let _ = writeln!(out, "+{line}");
    }
    out
}

fn synthetic_deleted_file_section(path: &str, lines: &[String]) -> String {
    let mut out = format!(
        "diff --git a/{path} b/{path}\n\
         deleted file mode 100644\n\
         index 1234567..0000000\n\
         --- a/{path}\n\
         +++ /dev/null\n\
         @@ -1,{} +0,0 @@\n",
        lines.len()
    );
    for line in lines {
        let _ = writeln!(out, "-{line}");
    }
    out
}

fn synthetic_modified_file_section(path: &str, count: usize) -> String {
    let mut out = format!(
        "diff --git a/{path} b/{path}\n\
         index 1111111..2222222 100644\n\
         --- a/{path}\n\
         +++ b/{path}\n\
         @@ -1,{count} +1,{count} @@\n"
    );
    for i in 1..=count {
        let _ = writeln!(out, "-checksum_{i:03} = \"{}\"", "a".repeat(48));
        let _ = writeln!(out, "+checksum_{i:03} = \"{}\"", "b".repeat(48));
    }
    out
}

fn synthetic_binary_patch_section(path: &str, data_lines: usize) -> String {
    // 'z' encodes 52 raw bytes -> 1 + 13 * 5 = 66 chars (valid Git base85 line).
    let line = format!("z{}\n", "01234".repeat(13));
    let mut out = format!(
        "diff --git a/{path} b/{path}\n\
         index 1111111..2222222 100644\n\
         GIT binary patch\n\
         literal 14280\n"
    );
    for _ in 0..data_lines {
        out.push_str(&line);
    }
    out.push_str("\ndelta 312\n");
    out.push_str("WcmX@WbAV?;3eSHy$jRSuffWFw9uDsS\n\n");
    out
}

struct FailOnNthStore {
    inner: InMemoryStore,
    fail_on_call: usize,
    fail_deletes: bool,
    calls: std::sync::atomic::AtomicUsize,
}

impl FailOnNthStore {
    fn new(fail_on_call: usize) -> Self {
        Self {
            inner: InMemoryStore::new(),
            fail_on_call,
            fail_deletes: false,
            calls: std::sync::atomic::AtomicUsize::new(0),
        }
    }

    fn failing_deletes(fail_on_call: usize) -> Self {
        Self {
            fail_deletes: true,
            ..Self::new(fail_on_call)
        }
    }
}

impl StashStore for FailOnNthStore {
    fn stash(&self, content: &str) -> Result<StashWrite, StashError> {
        let call = self.calls.fetch_add(1, std::sync::atomic::Ordering::SeqCst) + 1;
        if call == self.fail_on_call {
            return Err(StashError::Backend("simulated disk full".into()));
        }
        self.inner.stash(content)
    }

    fn retrieve(&self, key: &str) -> Result<Option<String>, StashError> {
        self.inner.retrieve(key)
    }

    fn delete(&self, key: &str, generation: u64) -> Result<bool, StashError> {
        if self.fail_deletes {
            return Err(StashError::Backend("simulated delete failure".into()));
        }
        self.inner.delete(key, generation)
    }

    fn len(&self) -> usize {
        self.inner.len()
    }

    fn evict_expired(&self) -> Result<usize, StashError> {
        self.inner.evict_expired()
    }
}

#[test]
fn no_prefix_git_sections_fold_and_recover_exact_bytes() {
    let lines: Vec<String> = (1..=160)
        .map(|i| format!("entry_{i:03} = \"{}\"", "v".repeat(40)))
        .collect();
    for (template_path, path, default_diff, folded_label) in [
        (
            "lock/Cargo.lock",
            "lock/Cargo.lock",
            synthetic_modified_file_section("lock/Cargo.lock", 24),
            "[Folded lockfile:",
        ),
        (
            "pnpm-lock.yaml",
            r#""new space/\345\233\272/pnpm-lock.yaml""#,
            synthetic_new_file_section("pnpm-lock.yaml", &lines[..32]),
            "[Folded lockfile:",
        ),
        (
            "gone.rs",
            "gone.rs",
            synthetic_deleted_file_section("gone.rs", &lines),
            "[Folded deleted file:",
        ),
    ] {
        let input = default_diff
            .replace(&format!("a/{template_path}"), path)
            .replace(&format!("b/{template_path}"), path);
        let store = InMemoryStore::new();

        let without_recovery =
            DiffCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::None);
        assert_eq!(without_recovery.output, input, "{path}");
        assert!(without_recovery.stash_writes.is_empty(), "{path}");

        let result = DiffCompressor.compress(&input, Some(&store));
        assert_eq!(result.operations, [DiffOperation::Reduction], "{path}");
        assert_eq!(result.recoverability, Recoverability::Retrievable, "{path}");
        assert!(result.output.contains(folded_label), "{path}");
        assert_eq!(result.stash_writes.len(), 1, "{path}");
        let key = &result.stash_writes[0].key;
        assert_eq!(
            tokenless_ccr::recovery_hashes(&result.output, &RecoveryMethod::Shell),
            [key.as_str()],
            "{path}"
        );
        assert_eq!(
            store.retrieve(key).unwrap().as_deref(),
            Some(input.as_str()),
            "{path}"
        );
    }
}

#[test]
fn no_prefix_git_sections_can_crop_ordinary_code_context() {
    let head = GIT_HEAD
        .replace("a/src/lib.rs", "src/lib.rs")
        .replace("b/src/lib.rs", "src/lib.rs");
    let input = format!("{head}{}", croppable_hunk(80));
    let rendered = vcs::diff::render(&input).expect("croppable git --no-prefix output");
    assert!(rendered.len() < input.len());
    assert!(rendered.contains(&head));
    assert!(rendered.contains("-old_value\n+new_value\n"));
    assert!(!rendered.contains("[Folded "));
}

#[test]
fn tier1_lockfiles_codegen_and_minified_fold_while_exclusions_and_short_files_do_not() {
    let store = InMemoryStore::new();
    let long_lines: Vec<String> = (1..=35)
        .map(|i| format!("entry_{i:03} = \"{}\"", "v".repeat(40)))
        .collect();

    // Modified, new, and deleted Tier-1 files all fold independently with zero top Stash.
    for (section, expected_label) in [
        (
            synthetic_modified_file_section("Cargo.lock", 20),
            "lockfile",
        ),
        (
            synthetic_new_file_section("web/package-lock.json", &long_lines),
            "lockfile",
        ),
        (
            synthetic_deleted_file_section("yarn.lock", &long_lines),
            "lockfile",
        ),
        (
            synthetic_new_file_section("api/v1/service.pb.go", &long_lines),
            "generated file",
        ),
        (
            synthetic_new_file_section("proto/types_pb2.py", &long_lines),
            "generated file",
        ),
        (
            synthetic_new_file_section("src/schema.generated.ts", &long_lines),
            "generated file",
        ),
        (
            synthetic_new_file_section("dist/bundle.min.js", &long_lines),
            "minified asset",
        ),
        (
            synthetic_new_file_section("dist/bundle.min.css.map", &long_lines),
            "minified asset",
        ),
    ] {
        // Stage 1 and render() never fold.
        assert!(vcs::diff::render(&section).is_none());
        let s1 = DiffCompressor.compress_with_recovery(&section, None, &RecoveryMethod::None);
        assert_eq!(s1.output, section);
        assert!(s1.stash_writes.is_empty());

        let s2 = DiffCompressor.compress(&section, Some(&store));
        assert_eq!(s2.operations, [DiffOperation::Reduction]);
        assert_eq!(s2.recoverability, Recoverability::Retrievable);
        assert_eq!(s2.stash_writes.len(), 1);
        assert!(
            s2.output.contains(&format!("[Folded {expected_label}:")),
            "expected {expected_label} stub in:\n{}",
            s2.output
        );
        assert!(
            s2.output
                .starts_with("[1 large section folded; retrieve per file if needed.]\n")
        );
        assert_eq!(
            tokenless_ccr::recovery_hashes(&s2.output, &RecoveryMethod::Shell),
            [s2.stash_writes[0].key.as_str()]
        );
        assert_eq!(
            store.retrieve(&s2.stash_writes[0].key).unwrap().as_deref(),
            Some(section.as_str())
        );
    }

    // Spaced and C-quoted lockfile paths also decode and fold cleanly.
    let mut spaced_lock = String::from(
        "diff --git a/my app/pnpm-lock.yaml b/my app/pnpm-lock.yaml\n\
         new file mode 100644\n\
         index 0000000..1234567\n\
         --- /dev/null\n\
         +++ b/my app/pnpm-lock.yaml\t\n\
         @@ -0,0 +1,35 @@\n",
    );
    for line in &long_lines {
        let _ = writeln!(spaced_lock, "+{line}");
    }
    let spaced_res = DiffCompressor.compress(&spaced_lock, Some(&store));
    assert_eq!(spaced_res.operations, [DiffOperation::Reduction]);
    assert!(spaced_res.output.contains("[Folded lockfile: +35 lines."));
    assert_eq!(
        store
            .retrieve(&spaced_res.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(spaced_lock.as_str())
    );

    // C-quoted new and deleted lockfile paths decode and preserve exact raw bytes.
    let mut quoted_new = String::from(
        "diff --git \"a/dir/\\344\\270\\255\\346\\226\\207/Cargo.lock\" \"b/dir/\\344\\270\\255\\346\\226\\207/Cargo.lock\"\n\
         new file mode 100644\n\
         index 0000000..1234567\n\
         --- /dev/null\n\
         +++ \"b/dir/\\344\\270\\255\\346\\226\\207/Cargo.lock\"\n\
         @@ -0,0 +1,35 @@\n",
    );
    let mut quoted_del = String::from(
        "diff --git \"a/dir/\\344\\270\\255\\346\\226\\207/Cargo.lock\" \"b/dir/\\344\\270\\255\\346\\226\\207/Cargo.lock\"\n\
         deleted file mode 100644\n\
         index 1234567..0000000\n\
         --- \"a/dir/\\344\\270\\255\\346\\226\\207/Cargo.lock\"\n\
         +++ /dev/null\n\
         @@ -1,35 +0,0 @@\n",
    );
    for line in &long_lines {
        let _ = writeln!(quoted_new, "+{line}");
        let _ = writeln!(quoted_del, "-{line}");
    }
    for (section, expected_stub) in [
        (&quoted_new, "[Folded lockfile: +35 lines."),
        (&quoted_del, "[Folded lockfile: -35 lines."),
    ] {
        let res = DiffCompressor.compress(section, Some(&store));
        assert_eq!(res.operations, [DiffOperation::Reduction]);
        assert!(res.output.contains(expected_stub));
        assert_eq!(res.stash_writes.len(), 1);
        assert_eq!(
            store.retrieve(&res.stash_writes[0].key).unwrap().as_deref(),
            Some(section.as_str())
        );
    }

    // CRLF folded lockfile preserves `\r\n` on its stub and stashes exact CRLF bytes.
    let crlf_lock = synthetic_new_file_section("Cargo.lock", &long_lines).replace('\n', "\r\n");
    let crlf_res = DiffCompressor.compress(&crlf_lock, Some(&store));
    assert_eq!(crlf_res.operations, [DiffOperation::Reduction]);
    assert!(crlf_res.output.contains("[Folded lockfile: +35 lines."));
    assert!(
        crlf_res.output.contains("]\r\n"),
        "CRLF folded stub must keep \\r\\n ending: {:?}",
        crlf_res.output
    );
    assert_eq!(
        store
            .retrieve(&crlf_res.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(crlf_lock.as_str())
    );

    // Threshold boundary: 29 lines (< 30) does NOT fold.
    let under_30 = synthetic_new_file_section("Cargo.lock", &long_lines[..29]);
    let store_before = store.len();
    let res_29 = DiffCompressor.compress(&under_30, Some(&store));
    assert_eq!(res_29.output, under_30);
    assert!(res_29.stash_writes.is_empty());

    // Explicit exclusions: .snap, .svg, *.generated.snap, *.generated.svg, and
    // arbitrary vendor/ paths never fold even with 160+ lines.
    let huge_lines: Vec<String> = (1..=160)
        .map(|i| format!("row_{i:03} = \"{}\"", "x".repeat(48)))
        .collect();
    for excluded in [
        synthetic_new_file_section("tests/snapshot.snap", &huge_lines),
        synthetic_new_file_section("tests/api.generated.snap", &huge_lines),
        synthetic_new_file_section("assets/logo.svg", &huge_lines),
        synthetic_new_file_section("assets/logo.generated.svg", &huge_lines),
        synthetic_new_file_section("vendor/thirdparty/util.go", &huge_lines),
    ] {
        let res = DiffCompressor.compress(&excluded, Some(&store));
        assert_eq!(res.output, excluded, "excluded path must not fold");
        assert!(res.stash_writes.is_empty());
    }
    assert_eq!(store.len(), store_before);
}

#[test]
fn git_binary_patch_folds_in_stage2_preserves_in_stage1_and_fails_open_when_truncated() {
    let store = InMemoryStore::new();
    let bin_section = synthetic_binary_patch_section("assets/logo.png", 12);

    // Stage 1 / no-stash keeps binary patch untouched without errors.
    let s1 = DiffCompressor.compress_with_recovery(&bin_section, None, &RecoveryMethod::None);
    assert_eq!(s1.output, bin_section);
    assert!(s1.stash_writes.is_empty());

    // Stage 2 folds binary patch with declared byte sizes and exact raw stash.
    let s2 = DiffCompressor.compress(&bin_section, Some(&store));
    assert_eq!(s2.operations, [DiffOperation::Reduction]);
    assert_eq!(s2.recoverability, Recoverability::Retrievable);
    assert_eq!(s2.stash_writes.len(), 1);
    assert!(s2.output.contains(
        "GIT binary patch\n[Folded GIT binary patch: literal 14280 bytes, delta 312 bytes."
    ));
    assert_eq!(
        store.retrieve(&s2.stash_writes[0].key).unwrap().as_deref(),
        Some(bin_section.as_str())
    );

    // Colored binary patch headers clean in Stage 1 without folding and preserve
    // Stage 1 fallback alongside Stage 2 folding.
    let colored_bin = bin_section
        .replace(
            "diff --git a/assets/logo.png b/assets/logo.png\n",
            "\x1b[1mdiff --git a/assets/logo.png b/assets/logo.png\x1b[m\n",
        )
        .replace(
            "index 1111111..2222222 100644\n",
            "\x1b[1mindex 1111111..2222222 100644\x1b[m\n",
        );
    let col_s1 = DiffCompressor.compress_with_recovery(&colored_bin, None, &RecoveryMethod::None);
    assert_eq!(col_s1.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(col_s1.output, bin_section);
    assert!(col_s1.stash_writes.is_empty());

    let col_s2 = DiffCompressor.compress(&colored_bin, Some(&store));
    assert_eq!(
        col_s2.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert!(!col_s2.output.contains('\x1b'));
    assert_eq!(
        col_s2.lossless_fallback.as_ref().map(|f| f.output.as_str()),
        Some(bin_section.as_str())
    );
    assert_eq!(
        store
            .retrieve(&col_s2.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(colored_bin.as_str())
    );

    // Tiny binary patch is parsed cleanly (does not poison surrounding code)
    // and stays verbatim instead of bloating into a larger stub.
    let tiny_bin = "diff --git a/tiny.bin b/tiny.bin\n\
        index 1111111..2222222 100644\n\
        GIT binary patch\n\
        delta 22\n\
        WcmX@WbAV?;3eSHy$jRSuffWFw9uDsS\n\
        \n\
        delta 11\n\
        ScmX@WbAV@K!3EZd4Fv!mp#=~C\n\
        \n";
    let store_before = store.len();
    let tiny_standalone = DiffCompressor.compress(tiny_bin, Some(&store));
    assert_eq!(tiny_standalone.output, tiny_bin);
    assert!(tiny_standalone.stash_writes.is_empty());
    assert_eq!(store.len(), store_before);

    let tiny_plus_code = format!("{tiny_bin}{GIT_HEAD}{}", large_croppable_hunk(80));
    let mixed_tiny = DiffCompressor.compress(&tiny_plus_code, Some(&store));
    assert_eq!(mixed_tiny.operations, [DiffOperation::Reduction]);
    assert!(mixed_tiny.output.contains(tiny_bin));
    assert!(mixed_tiny.output.contains("@@ -79,4 +79,4 @@ fn demo()"));
    assert_eq!(mixed_tiny.stash_writes.len(), 1);

    // Real Git binary additions (`new file mode`, reverse `literal 0` with
    // compressed empty zlib payload `HcmV?d00001`) and deletions (`deleted file
    // mode`, forward `literal 0` with `HcmV?d00001`) fold cleanly and never
    // poison surrounding code files.
    let zline = format!("z{}\n", "01234".repeat(13));
    let mut added_bin = String::from(
        "diff --git a/assets/new.png b/assets/new.png\n\
         new file mode 100644\n\
         index 0000000..2222222\n\
         GIT binary patch\n\
         literal 14280\n",
    );
    for _ in 0..12 {
        added_bin.push_str(&zline);
    }
    added_bin.push_str("\nliteral 0\nHcmV?d00001\n\n");

    let mut deleted_bin = String::from(
        "diff --git a/assets/old.png b/assets/old.png\n\
         deleted file mode 100644\n\
         index 2222222..0000000\n\
         GIT binary patch\n\
         literal 0\n\
         HcmV?d00001\n\
         \n\
         literal 14280\n",
    );
    for _ in 0..12 {
        deleted_bin.push_str(&zline);
    }
    deleted_bin.push('\n');

    for (section, expected_stub) in [
        (
            &added_bin,
            "GIT binary patch\n[Folded GIT binary patch: literal 14280 bytes, literal 0 bytes.",
        ),
        (
            &deleted_bin,
            "GIT binary patch\n[Folded GIT binary patch: literal 0 bytes, literal 14280 bytes.",
        ),
    ] {
        let res = DiffCompressor.compress(section, Some(&store));
        assert_eq!(res.operations, [DiffOperation::Reduction]);
        assert!(res.output.contains(expected_stub));
        assert_eq!(res.stash_writes.len(), 1);
        assert_eq!(
            store.retrieve(&res.stash_writes[0].key).unwrap().as_deref(),
            Some(section.as_str())
        );
    }

    // Truncated or malformed binary patches (missing closing blank line, cut
    // base85 line, payload-less `literal 0`, or u32-overflowing base85 group)
    // fail open with zero Stash writes.
    let truncated_no_blank = bin_section.trim_end_matches('\n').to_owned();
    let truncated_mid = &bin_section[..bin_section.len() - 40];
    let bad_empty_literal_0 = added_bin.replace("literal 0\nHcmV?d00001\n\n", "literal 0\n\n");
    let bad_base85_overflow = bin_section.replace(
        "delta 312\nWcmX@WbAV?;3eSHy$jRSuffWFw9uDsS\n\n",
        "literal 1\nA~~~~~\n\n",
    );
    let store_before = store.len();
    for bad in [
        truncated_no_blank.as_str(),
        truncated_mid,
        bad_empty_literal_0.as_str(),
        bad_base85_overflow.as_str(),
    ] {
        let res = DiffCompressor.compress(bad, Some(&store));
        assert_eq!(res.output, bad);
        assert!(res.stash_writes.is_empty());
    }
    assert_eq!(store.len(), store_before);
}

#[test]
fn generated_comment_header_and_large_deletion_enforce_strict_boundaries() {
    let store = InMemoryStore::new();

    // 1. Generated header on new file (>= 80 lines) folds; 79 lines does not.
    let mut gen_lines = vec![
        "// Code generated by protoc-gen-rust. DO NOT EDIT.".to_owned(),
        "pub mod schema {".to_owned(),
    ];
    for i in 1..=78 {
        gen_lines.push(format!(
            "    pub const FIELD_{i:03}: &str = \"{}\";",
            "k".repeat(32)
        ));
    }
    let gen_80 = synthetic_new_file_section("src/api_types.rs", &gen_lines);
    let gen_79 = synthetic_new_file_section("src/api_types.rs", &gen_lines[..79]);

    let res_80 = DiffCompressor.compress(&gen_80, Some(&store));
    assert_eq!(res_80.operations, [DiffOperation::Reduction]);
    assert!(res_80.output.contains("[Folded generated file: +80 lines."));

    let res_79 = DiffCompressor.compress(&gen_79, Some(&store));
    assert_eq!(res_79.output, gen_79);
    assert!(res_79.stash_writes.is_empty());

    // 2. Modified file starting at +1, with top header comment folds (>= 80 lines),
    //    whereas a mid-file hunk (+50,) containing the same marker does NOT fold.
    let mut mod_top = String::from(
        "diff --git a/src/bindings.rs b/src/bindings.rs\n\
         index 1111111..2222222 100644\n\
         --- a/src/bindings.rs\n\
         +++ b/src/bindings.rs\n\
         @@ -1,4 +1,82 @@\n\
         \x20// @generated\n\
         \x20// module bindings\n",
    );
    for i in 1..=78 {
        let _ = writeln!(
            mod_top,
            "+pub const ITEM_{i:03}: &str = \"{}\";",
            "v".repeat(32)
        );
    }
    mod_top.push_str(" // tail 1\n // tail 2\n");
    let res_top = DiffCompressor.compress(&mod_top, Some(&store));
    assert_eq!(res_top.operations, [DiffOperation::Reduction]);
    assert!(res_top.output.contains("[Folded generated file:"));

    let mut mid_file = String::from(
        "diff --git a/src/notes.rs b/src/notes.rs\n\
         index 1111111..2222222 100644\n\
         --- a/src/notes.rs\n\
         +++ b/src/notes.rs\n\
         @@ -50,2 +50,84 @@\n\
         \x20fn example() {\n\
         +// Code generated by tool. DO NOT EDIT.\n",
    );
    for i in 1..=81 {
        let _ = writeln!(mid_file, "+    let x_{i:03} = \"{}\";", "v".repeat(32));
    }
    mid_file.push_str(" }\n");
    let res_mid = DiffCompressor.compress(&mid_file, Some(&store));
    assert_eq!(res_mid.output, mid_file);
    assert!(res_mid.stash_writes.is_empty());

    // Non-comment string literal on line 2 must not trigger generated-header folding,
    // even when line 1 is a single-line `/* ... */` comment longer than 256 bytes.
    let mut code_literal = vec![
        format!("/* {} */", "c".repeat(320)),
        "pub const BANNER: &str = \"Code generated by tool. DO NOT EDIT.\";".to_owned(),
    ];
    for i in 1..=80 {
        code_literal.push(format!(
            "pub const V_{i:03}: &str = \"{}\";",
            "w".repeat(32)
        ));
    }
    let non_comment = synthetic_new_file_section("src/banner.rs", &code_literal);
    let res_lit = DiffCompressor.compress(&non_comment, Some(&store));
    assert_eq!(res_lit.output, non_comment);
    assert!(res_lit.stash_writes.is_empty());

    // 3. Large whole-file deletion: deleted > 150 lines folds; 150 lines does NOT;
    //    200 `-` lines inside a modified (non-deleted) file NEVER fold.
    let del_lines: Vec<String> = (1..=151)
        .map(|i| {
            format!(
                "pub fn legacy_{i:03}() -> usize {{ {i} }} // {}",
                "d".repeat(24)
            )
        })
        .collect();
    let del_151 = synthetic_deleted_file_section("src/legacy.rs", &del_lines);
    let del_150 = synthetic_deleted_file_section("src/legacy.rs", &del_lines[..150]);

    let res_151 = DiffCompressor.compress(&del_151, Some(&store));
    assert_eq!(res_151.operations, [DiffOperation::Reduction]);
    assert!(res_151.output.contains("[Folded deleted file: -151 lines."));

    let res_150 = DiffCompressor.compress(&del_150, Some(&store));
    assert_eq!(res_150.output, del_150);
    assert!(res_150.stash_writes.is_empty());

    let mut mod_big_del = String::from(
        "diff --git a/src/refactor.rs b/src/refactor.rs\n\
         index 1111111..2222222 100644\n\
         --- a/src/refactor.rs\n\
         +++ b/src/refactor.rs\n\
         @@ -1,201 +1,1 @@\n",
    );
    for i in 1..=200 {
        let _ = writeln!(
            mod_big_del,
            "-fn old_{i:03}() {{ /* {} */ }}",
            "r".repeat(24)
        );
    }
    mod_big_del.push_str(" fn keep() {}\n");
    let res_mod_del = DiffCompressor.compress(&mod_big_del, Some(&store));
    assert_eq!(res_mod_del.output, mod_big_del);
    assert!(res_mod_del.stash_writes.is_empty());
}

#[test]
fn multi_key_stash_separates_non_folded_top_stash_omits_when_unused_and_rolls_back_on_error() {
    let preamble = "commit 9f8e7d6c5b4a3210fedcba9876543210abcdef12\n\
        Author: Alice <alice@example.com>\n\
        Date:   Mon Dec 8 15:00:00 2026 +0800\n\
        \n\
            feat: update lockfile and icon\n\
        \n";
    let croppable_code = format!("{GIT_HEAD}{}", large_croppable_hunk(80));
    let short_code = "diff --git a/src/main.rs b/src/main.rs\n\
        index 1111111..2222222 100644\n\
        --- a/src/main.rs\n\
        +++ b/src/main.rs\n\
        @@ -1,3 +1,3 @@\n\
        \x20fn main() {\n\
        -    v1();\n\
        +    v2();\n\
        \x20}\n";
    let lock_section = synthetic_modified_file_section("Cargo.lock", 25);
    let bin_section = synthetic_binary_patch_section("assets/logo.png", 10);

    // 1. Mixed diff (preamble + croppable code + lockfile + binary patch):
    //    writes 3 keys (top non-folded ONLY + lockfile + binary), compatible
    //    with both Shell and Tool recovery methods.
    let mixed = format!("{preamble}{croppable_code}{lock_section}{bin_section}");
    for method in [
        RecoveryMethod::Shell,
        RecoveryMethod::tool("custom_retrieve").unwrap(),
    ] {
        let store = InMemoryStore::new();
        let outcome = DiffCompressor.compress_with_recovery(&mixed, Some(&store), &method);
        assert_eq!(outcome.operations, [DiffOperation::Reduction]);
        assert_eq!(outcome.recoverability, Recoverability::Retrievable);
        assert_eq!(outcome.stash_writes.len(), 3);
        assert!(
            outcome
                .output
                .contains("[Diff context reduced; 2 large sections folded.")
        );
        assert!(outcome.output.ends_with("\n[End diff]"));

        let hashes = tokenless_ccr::recovery_hashes(&outcome.output, &method);
        assert_eq!(hashes.len(), 3);
        let expected_top = format!("{preamble}{croppable_code}");
        assert_eq!(
            store.retrieve(hashes[0]).unwrap().as_deref(),
            Some(expected_top.as_str()),
            "top shared stash must contain only non-folded slices"
        );
        assert_eq!(
            store.retrieve(hashes[1]).unwrap().as_deref(),
            Some(lock_section.as_str())
        );
        assert_eq!(
            store.retrieve(hashes[2]).unwrap().as_deref(),
            Some(bin_section.as_str())
        );
    }

    // 2. Fold-only diff (uncropped short_code + lockfile): zero top shared Stash!
    let fold_only = format!("{short_code}{lock_section}");
    let store_fo = InMemoryStore::new();
    let fo = DiffCompressor.compress(&fold_only, Some(&store_fo));
    assert_eq!(fo.operations, [DiffOperation::Reduction]);
    assert_eq!(fo.stash_writes.len(), 1);
    assert_eq!(store_fo.len(), 1);
    assert!(
        fo.output
            .starts_with("[1 large section folded; retrieve per file if needed.]\n")
    );
    assert!(fo.output.contains(short_code));
    assert_eq!(
        store_fo
            .retrieve(&fo.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(lock_section.as_str())
    );

    // 3. Duplicate identical folded sections in multi-commit git log -p deduplicate to 1 key.
    let dup_log = format!(
        "{preamble}{lock_section}\n\
         commit 1234567890abcdef1234567890abcdef12345678\n\
         Author: Bob <bob@example.com>\n\
         Date:   Mon Dec 8 16:00:00 2026 +0800\n\
         \n\
             chore: repeat lockfile\n\
         \n\
         {lock_section}"
    );
    let store_dup = InMemoryStore::new();
    let dup_res = DiffCompressor.compress(&dup_log, Some(&store_dup));
    assert_eq!(dup_res.stash_writes.len(), 1);
    assert_eq!(store_dup.len(), 1);
    let dup_hashes = tokenless_ccr::recovery_hashes(&dup_res.output, &RecoveryMethod::Shell);
    assert_eq!(dup_hashes.len(), 2);
    assert_eq!(dup_hashes[0], dup_hashes[1]);

    // 4. Mid-batch Stash failure on 3rd write rolls back newly created writes
    //    (0..2) while preserving pre-existing rows owned by earlier runs.
    let failing = FailOnNthStore::new(3);
    // Pre-populate top_payload so call #1 returns created=false, call #2 creates
    // lock_section (created=true), and call #3 fails on bin_section!
    let pre_existing_top = format!("{preamble}{croppable_code}");
    let pre = failing.inner.stash(&pre_existing_top).unwrap();
    assert_eq!(failing.len(), 1);

    let failed = DiffCompressor.compress(&mixed, Some(&failing));
    assert!(failed.operations.is_empty());
    assert!(failed.stash_writes.is_empty());
    assert_eq!(failed.metrics.stash_errors, 1);
    assert_eq!(failed.output, mixed);
    // Only the pre-existing row survives; the created lock_section row was rolled back!
    assert_eq!(failing.len(), 1);
    assert_eq!(
        failing.retrieve(&pre.key).unwrap().as_deref(),
        Some(pre_existing_top.as_str())
    );

    // 5. If mid-batch rollback deletion itself errors, report both the write
    //    error and the failed rollback deletion in `stash_errors`.
    let double_fault = FailOnNthStore::failing_deletes(3);
    let _ = double_fault.inner.stash(&pre_existing_top).unwrap();
    let double_failed = DiffCompressor.compress(&mixed, Some(&double_fault));
    assert!(double_failed.operations.is_empty());
    assert!(double_failed.stash_writes.is_empty());
    assert_eq!(double_failed.metrics.stash_errors, 2);
    assert_eq!(double_failed.output, mixed);
}

#[test]
fn colored_diff_residual_sgr_and_host_trimmed_eof_interact_cleanly_with_folding() {
    let store = InMemoryStore::new();

    // 1. Colored Cargo.lock containing trailing-whitespace highlight (\x1b[41m)
    //    inside the folded body: Stage 1 stays strict (passes through intact),
    //    Stage 2 folds cleanly with zero ESC and no lossless_fallback.
    let mut colored_ws_lock = String::from(
        "\x1b[1mdiff --git a/Cargo.lock b/Cargo.lock\x1b[m\n\
         \x1b[1mindex 1111111..2222222 100644\x1b[m\n\
         \x1b[1m--- a/Cargo.lock\x1b[m\n\
         \x1b[1m+++ b/Cargo.lock\x1b[m\n\
         \x1b[36m@@ -1,20 +1,20 @@\x1b[m\n",
    );
    for i in 1..=20 {
        let _ = writeln!(
            colored_ws_lock,
            "\x1b[31m-old_pkg_{i:02} = \"{}\"\x1b[m",
            "a".repeat(32)
        );
        let ws = if i == 10 { "\x1b[m\x1b[41m  " } else { "" };
        let _ = writeln!(
            colored_ws_lock,
            "\x1b[32m+\x1b[m\x1b[32mnew_pkg_{i:02} = \"{}\"{ws}\x1b[m",
            "b".repeat(32)
        );
    }
    let s1 = DiffCompressor.compress_with_recovery(&colored_ws_lock, None, &RecoveryMethod::None);
    assert_eq!(s1.output, colored_ws_lock);
    assert!(s1.operations.is_empty());

    let s2 = DiffCompressor.compress(&colored_ws_lock, Some(&store));
    assert_eq!(
        s2.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert!(!s2.output.contains('\x1b'));
    assert!(s2.output.contains("[Folded lockfile:"));
    assert!(s2.lossless_fallback.is_none());
    assert_eq!(s2.stash_writes.len(), 1);
    assert_eq!(
        store.retrieve(&s2.stash_writes[0].key).unwrap().as_deref(),
        Some(colored_ws_lock.as_str())
    );

    // 2. Residual SGR (\x1b[41m) inside a NON-folded code section alongside a
    //    foldable Cargo.lock still fails open completely with zero Stash writes.
    let bad_code = colored_git_diff(80).replace(
        "\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\n",
        "\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\x1b[41m  \x1b[m\n",
    );
    let poisoned = format!("{bad_code}{colored_ws_lock}");
    let store_before = store.len();
    let res_poisoned = DiffCompressor.compress(&poisoned, Some(&store));
    assert_eq!(res_poisoned.output, poisoned);
    assert!(res_poisoned.operations.is_empty());
    assert!(res_poisoned.stash_writes.is_empty());
    assert_eq!(store.len(), store_before);

    // 3. Uncropped colored code with default Git `+` sign-split + folded Cargo.lock:
    //    writes top shared Stash for ONLY the colored code section + per-file Stash
    //    for Cargo.lock, with zero ESC in output.
    let mut sign_split_code = String::from(
        "\x1b[1mdiff --git a/src/app.rs b/src/app.rs\x1b[m\n\
         \x1b[1mindex 1111111..2222222 100644\x1b[m\n\
         \x1b[1m--- a/src/app.rs\x1b[m\n\
         \x1b[1m+++ b/src/app.rs\x1b[m\n\
         \x1b[36m@@ -1,2 +1,3 @@\x1b[m\n\
         \x20fn app() {}\x1b[m\n\
         \x1b[32m+\x1b[m\x1b[32mfn extra() {}\x1b[m\n\
         \x20// end\x1b[m\n",
    );
    let lock_plain = synthetic_modified_file_section("Cargo.lock", 25);
    let mixed_sign_split = format!("{sign_split_code}{lock_plain}");
    let ss_res = DiffCompressor.compress(&mixed_sign_split, Some(&store));
    assert_eq!(
        ss_res.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert!(!ss_res.output.contains('\x1b'));
    assert!(ss_res.output.contains("ANSI styling removed."));
    assert_eq!(ss_res.stash_writes.len(), 2);
    let ss_hashes = tokenless_ccr::recovery_hashes(&ss_res.output, &RecoveryMethod::Shell);
    assert_eq!(ss_hashes.len(), 2);
    assert_eq!(
        store.retrieve(ss_hashes[0]).unwrap().as_deref(),
        Some(sign_split_code.as_str())
    );
    assert_eq!(
        store.retrieve(ss_hashes[1]).unwrap().as_deref(),
        Some(lock_plain.as_str())
    );
    sign_split_code.clear();

    // 4. Host-trimmed EOF `\n` on the final folded Cargo.lock (plain & colored):
    //    Stage 1 fails open, Stage 2 folds with exact received bytes stashed and
    //    omits `[End diff]`; truncated colored EOF without reset fails open.
    let trimmed_lock = colored_ws_lock.trim_end_matches('\n');
    let trim_s1 = DiffCompressor.compress_with_recovery(trimmed_lock, None, &RecoveryMethod::None);
    assert_eq!(trim_s1.output, trimmed_lock);
    assert!(trim_s1.operations.is_empty());

    let trim_s2 = DiffCompressor.compress(trimmed_lock, Some(&store));
    assert_eq!(
        trim_s2.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert!(!trim_s2.output.contains("[End diff]"));
    assert!(!trim_s2.output.contains('\x1b'));
    assert!(trim_s2.output.contains("[Folded lockfile:"));
    assert_eq!(
        store
            .retrieve(&trim_s2.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(trimmed_lock)
    );

    let truncated_colored_eof = &trimmed_lock[..trimmed_lock.len() - 5];
    let store_before = store.len();
    let res_trunc = DiffCompressor.compress(truncated_colored_eof, Some(&store));
    assert_eq!(res_trunc.output, truncated_colored_eof);
    assert!(res_trunc.stash_writes.is_empty());
    assert_eq!(store.len(), store_before);
}

#[test]
fn stage2_context_cropping_skips_small_and_marginal_diffs_with_zero_stash_writes() {
    let store = InMemoryStore::new();

    // 1. Small/medium diff (~980 tokens, < 1,500) skips Stage 2 context cropping
    //    even though cropping would drop ~800 tokens, writing zero Stash rows.
    let mut medium_diff = String::from(GIT_HEAD);
    medium_diff.push_str("@@ -1,42 +1,42 @@ fn service_handler()\n");
    for i in 1..=40 {
        let _ = writeln!(medium_diff, " let line_{i:02} = \"{}\";", "x".repeat(75));
    }
    medium_diff.push_str("-let mode = old_mode();\n+let mode = new_mode();\n let tail = true;\n");
    let medium_out = DiffCompressor.compress(&medium_diff, Some(&store));
    assert_eq!(medium_out.output, medium_diff);
    assert!(medium_out.operations.is_empty());
    assert_eq!(medium_out.recoverability, Recoverability::Lossless);
    assert!(medium_out.stash_writes.is_empty());
    assert_eq!(store.len(), 0);

    // 2. Diff >= 1,500 tokens whose context cropping saves < 250 net tokens
    //    (e.g., realistic `-U3` diff with many changed lines and minimal context)
    //    also skips Stage 2 context cropping with zero Stash writes.
    let mut large_marginal = String::from(GIT_HEAD);
    large_marginal.push_str("@@ -1,90 +1,90 @@ fn process_batch()\n");
    for i in 1..=6 {
        let _ = writeln!(large_marginal, " let ctx_{i:02} = \"{}\";", "m".repeat(70));
    }
    for i in 1..=83 {
        let _ = writeln!(large_marginal, "-let old_{i:02} = \"{}\";", "a".repeat(32));
        let _ = writeln!(large_marginal, "+let new_{i:02} = \"{}\";", "b".repeat(32));
    }
    large_marginal.push_str(" let tail = true;\n");
    let marginal_out = DiffCompressor.compress(&large_marginal, Some(&store));
    assert_eq!(marginal_out.output, large_marginal);
    assert!(marginal_out.operations.is_empty());
    assert_eq!(marginal_out.recoverability, Recoverability::Lossless);
    assert!(marginal_out.stash_writes.is_empty());
    assert_eq!(store.len(), 0);

    // 3. Unambiguous colored diff >= 1,500 Stage 1 tokens with marginal crop
    //    (< 250 tokens saved) stays in lossless Stage 1 ANSI cleanup (0 Stash).
    let mut colored_marginal = String::from(
        "\x1b[1mdiff --git a/src/lib.rs b/src/lib.rs\x1b[m\n\
         \x1b[1mindex 1234567..89abcde 100644\x1b[m\n\
         \x1b[1m--- a/src/lib.rs\x1b[m\n\
         \x1b[1m+++ b/src/lib.rs\x1b[m\n\
         \x1b[36m@@ -1,90 +1,90 @@\x1b[m\n",
    );
    for i in 1..=6 {
        let _ = writeln!(
            colored_marginal,
            " let ctx_{i:02} = \"{}\";\x1b[m",
            "m".repeat(70)
        );
    }
    for i in 1..=83 {
        let _ = writeln!(
            colored_marginal,
            "\x1b[31m-let old_{i:02} = \"{}\";\x1b[m",
            "a".repeat(32)
        );
        let _ = writeln!(
            colored_marginal,
            "\x1b[32m+let new_{i:02} = \"{}\";\x1b[m",
            "b".repeat(32)
        );
    }
    colored_marginal.push_str(" let tail = true;\x1b[m\n");
    let colored_marginal_out = DiffCompressor.compress(&colored_marginal, Some(&store));
    assert_eq!(
        colored_marginal_out.operations,
        [DiffOperation::TerminalCleanup]
    );
    assert_eq!(
        colored_marginal_out.recoverability,
        Recoverability::Lossless
    );
    assert!(colored_marginal_out.stash_writes.is_empty());
    assert!(!colored_marginal_out.output.contains('\x1b'));
    assert!(colored_marginal_out.output.contains("let ctx_01 ="));
    assert_eq!(store.len(), 0);

    // 4. Default colored Git diff (`+` sign-split) >= 1,500 post-ANSI tokens
    //    where ANSI stripping saves >= 16 tokens but context cropping would
    //    save < 250 extra tokens: Stage 2 cleans ALL ANSI (zero residual SGR)
    //    while leaving code context 100% uncropped!
    let sign_split_marginal = colored_marginal.replace("\x1b[32m+", "\x1b[32m+\x1b[m\x1b[32m");
    let ss_out = DiffCompressor.compress(&sign_split_marginal, Some(&store));
    assert_eq!(ss_out.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(ss_out.recoverability, Recoverability::Retrievable);
    assert_eq!(ss_out.stash_writes.len(), 1);
    assert!(!ss_out.output.contains('\x1b'));
    assert!(!ss_out.output.contains("[Diff context reduced"));
    assert!(ss_out.output.contains("let ctx_01 ="));
    assert!(ss_out.output.contains("let ctx_06 ="));
    assert_eq!(
        store
            .retrieve(&ss_out.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(sign_split_marginal.as_str())
    );

    // 5. Large diff (>= 1,500 tokens AND >= 250 net tokens saved) enters Stage 2
    //    context cropping cleanly and round-trips exact bytes from Stash.
    let large_diff = format!("{GIT_HEAD}{}", large_croppable_hunk(80));
    let large_out = DiffCompressor.compress(&large_diff, Some(&store));
    assert_eq!(large_out.operations, [DiffOperation::Reduction]);
    assert_eq!(large_out.recoverability, Recoverability::Retrievable);
    assert_eq!(large_out.stash_writes.len(), 1);
    assert!(large_out.output.contains("@@ -79,4 +79,4 @@ fn demo()"));
    assert_eq!(
        store
            .retrieve(&large_out.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(large_diff.as_str())
    );
}

#[test]
fn stage2_mixed_diff_folds_large_sections_without_cropping_small_or_marginal_code() {
    let lock_section = synthetic_modified_file_section("Cargo.lock", 40);

    // 1. Folded Cargo.lock + small croppable code diff (< 1,500 non-folded
    //    tokens): folds ONLY Cargo.lock with 1 per-file Stash key and ZERO top
    //    Stash key, leaving all code context 100% verbatim.
    let small_code = format!("{GIT_HEAD}{}", croppable_hunk(80));
    let mixed_small = format!("{small_code}{lock_section}");
    let store_small = InMemoryStore::new();
    let res_small = DiffCompressor.compress(&mixed_small, Some(&store_small));
    assert_eq!(res_small.operations, [DiffOperation::Reduction]);
    assert_eq!(res_small.recoverability, Recoverability::Retrievable);
    assert_eq!(res_small.stash_writes.len(), 1);
    assert_eq!(store_small.len(), 1);
    assert!(
        res_small
            .output
            .starts_with("[1 large section folded; retrieve per file if needed.]\n")
    );
    assert!(res_small.output.contains(&small_code));
    assert!(res_small.output.contains("[Folded lockfile:"));
    assert_eq!(
        store_small
            .retrieve(&res_small.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(lock_section.as_str())
    );

    // 2. Folded Cargo.lock + medium code diff (>= 1,500 non-folded tokens, but
    //    cropping saves < 250 extra tokens): still folds ONLY Cargo.lock with
    //    ZERO top Stash key and code 100% verbatim.
    let mut marginal_code = String::from(GIT_HEAD);
    marginal_code.push_str("@@ -1,90 +1,90 @@ fn run()\n");
    for i in 1..=6 {
        let _ = writeln!(marginal_code, " let keep_{i:02} = \"{}\";", "k".repeat(70));
    }
    for i in 1..=83 {
        let _ = writeln!(
            marginal_code,
            "-let before_{i:02} = \"{}\";",
            "a".repeat(32)
        );
        let _ = writeln!(marginal_code, "+let after_{i:02} = \"{}\";", "b".repeat(32));
    }
    marginal_code.push_str(" let end = true;\n");
    let mixed_marginal = format!("{marginal_code}{lock_section}");
    let store_marginal = InMemoryStore::new();
    let res_marginal = DiffCompressor.compress(&mixed_marginal, Some(&store_marginal));
    assert_eq!(res_marginal.operations, [DiffOperation::Reduction]);
    assert_eq!(res_marginal.stash_writes.len(), 1);
    assert_eq!(store_marginal.len(), 1);
    assert!(res_marginal.output.contains(&marginal_code));
    assert!(res_marginal.output.contains("[Folded lockfile:"));

    // 3. Folded Cargo.lock + small colored `+` sign-split croppable code file:
    //    drops marginal context cropping while still cleaning ALL ANSI on the
    //    code file with zero residual SGR (2 Stash keys: top ANSI + lockfile).
    let colored_small_code = colored_git_diff(80);
    let mixed_colored = format!("{colored_small_code}{lock_section}");
    let store_colored = InMemoryStore::new();
    let res_colored = DiffCompressor.compress(&mixed_colored, Some(&store_colored));
    assert_eq!(
        res_colored.operations,
        [DiffOperation::TerminalCleanup, DiffOperation::Reduction]
    );
    assert!(!res_colored.output.contains('\x1b'));
    assert!(res_colored.output.contains("ANSI styling removed."));
    assert!(!res_colored.output.contains("Diff context reduced"));
    assert_eq!(res_colored.output.matches(&"c".repeat(80)).count(), 10);
    assert_eq!(res_colored.stash_writes.len(), 2);
    let hashes = tokenless_ccr::recovery_hashes(&res_colored.output, &RecoveryMethod::Shell);
    assert_eq!(hashes.len(), 2);
    assert_eq!(
        store_colored.retrieve(hashes[0]).unwrap().as_deref(),
        Some(colored_small_code.as_str())
    );
    assert_eq!(
        store_colored.retrieve(hashes[1]).unwrap().as_deref(),
        Some(lock_section.as_str())
    );

    // 4. Folded Cargo.lock + genuinely large croppable code diff (>= 1,500
    //    non-folded tokens AND >= 250 extra crop savings): folds AND crops.
    let large_code = format!("{GIT_HEAD}{}", large_croppable_hunk(80));
    let mixed_large = format!("{large_code}{lock_section}");
    let store_large = InMemoryStore::new();
    let res_large = DiffCompressor.compress(&mixed_large, Some(&store_large));
    assert_eq!(res_large.operations, [DiffOperation::Reduction]);
    assert_eq!(res_large.stash_writes.len(), 2);
    assert!(
        res_large
            .output
            .contains("[Diff context reduced; 1 large section folded.")
    );
    assert!(res_large.output.contains("@@ -79,4 +79,4 @@ fn demo()"));
    assert!(res_large.output.contains("[Folded lockfile:"));
}

#[test]
fn stage2_non_folded_size_gate_measures_post_ansi_content_not_escape_overhead() {
    // Build a colored Git diff (`+` sign-split) whose raw ANSI-laden text
    // exceeds 1,500 estimated tokens (> 6,200 bytes) while its cleaned content
    // stays below 1,500 tokens (~1,050 tokens). ANSI escape overhead must NOT
    // trigger context cropping; Stage 2 runs `TerminalCleanup` only with zero
    // residual SGR and every context line intact.
    let mut input = String::from(
        "\x1b[1mdiff --git a/src/ansi.rs b/src/ansi.rs\x1b[m\n\
         \x1b[1mindex 1111111..2222222 100644\x1b[m\n\
         \x1b[1m--- a/src/ansi.rs\x1b[m\n\
         \x1b[1m+++ b/src/ansi.rs\x1b[m\n\
         \x1b[36m@@ -1,22 +1,182 @@\x1b[m\n",
    );
    for i in 1..=20 {
        let _ = writeln!(input, " let ctx_{i:02} = \"{}\";\x1b[m", "c".repeat(60));
    }
    for i in 1..=160 {
        let _ = writeln!(input, "\x1b[32m+\x1b[m\x1b[32mlet v_{i:03} = {i};\x1b[m");
    }
    input.push_str(" let tail_1 = 1;\x1b[m\n let tail_2 = 2;\x1b[m\n");
    assert!(tokenless_protocol::estimate_tokens(&input) >= 1_500);

    let store = InMemoryStore::new();
    let outcome = DiffCompressor.compress(&input, Some(&store));
    assert_eq!(outcome.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert_eq!(outcome.stash_writes.len(), 1);
    assert!(!outcome.output.contains('\x1b'));
    assert!(!outcome.output.contains("[Diff context reduced"));
    assert!(outcome.output.contains("let ctx_01 ="));
    assert!(outcome.output.contains("let ctx_20 ="));
    assert_eq!(
        store
            .retrieve(&outcome.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(input.as_str())
    );
}
