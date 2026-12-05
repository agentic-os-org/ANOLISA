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

fn colored_git_diff(width: usize) -> String {
    let mut out = String::from(
        "\x1b[1mdiff --git a/src/lib.rs b/src/lib.rs\x1b[m\n\
         \x1b[1mindex 1234567..89abcde 100644\x1b[m\n\
         \x1b[1m--- a/src/lib.rs\x1b[m\n\
         \x1b[1m+++ b/src/lib.rs\x1b[m\n\
         \x1b[36m@@ -1,12 +1,12 @@\x1b[m \x1b[mfn demo()\x1b[m\n",
    );
    for _ in 0..10 {
        let _ = writeln!(out, " {}\x1b[m", "c".repeat(width));
    }
    out.push_str(
        "\x1b[31m-old_value\x1b[m\n\x1b[32m+\x1b[m\x1b[32mnew_value\x1b[m\n tail_line\x1b[m\n",
    );
    out
}

fn colored_git_diff_unambiguous(width: usize) -> String {
    colored_git_diff(width).replace(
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
    let unambiguous = colored_git_diff_unambiguous(80);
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
        10,
        "Stage 1 fallback must retain full context"
    );

    // Default colored Git diff with `+` sign-split: Stage 2 still cleans + crops
    // with the untouched original in Stash, while omitting Stage 1 fallback so
    // error-path rejection returns the raw original instead of a half-cleaned patch.
    let ambiguous = colored_git_diff(80);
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
    let unambiguous = colored_git_diff_unambiguous(80);
    let outcome = DiffCompressor.compress(&unambiguous, Some(&FailingStore));
    assert_eq!(outcome.operations, [DiffOperation::TerminalCleanup]);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(outcome.metrics.stash_errors, 1);
    assert!(outcome.output.starts_with(GIT_HEAD));
    assert!(!outcome.output.contains('\x1b'));

    // Ambiguous `+` sign-split framing degrades to untouched raw input on Stash
    // failure rather than emitting a half-stripped patch.
    let ambiguous = colored_git_diff(80);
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
fn added_binary_summary_passes_through_while_git_binary_patch_still_fails_open() {
    let added_bin = "diff --git a/assets/icon.png b/assets/icon.png\n\
        new file mode 100644\n\
        index 0000000..1234567\n\
        Binary files /dev/null and b/assets/icon.png differ\n";
    let input = format!("{added_bin}{GIT_HEAD}{}", croppable_hunk(80));
    let view = vcs::diff::render(&input).expect("new binary summary must not block cropping");
    assert!(view.contains(added_bin));
    assert!(view.contains("@@ -9,4 +9,4 @@ fn demo()"));

    let binary_patch = format!(
        "diff --git a/assets/icon.png b/assets/icon.png\n\
         index 0000000..1234567 100644\n\
         GIT binary patch\n\
         literal 4\n\
         LcmZQzU|<0R00031\n\
         \n\
         {GIT_HEAD}{}",
        croppable_hunk(80)
    );
    assert!(
        vcs::diff::render(&binary_patch).is_none(),
        "GIT binary patch folding is deferred to PR-10b2"
    );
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
        let _ = writeln!(ambiguous_80, " line_{i:02}\x1b[m");
    }
    ambiguous_80.push_str("\x1b[31m-old\x1b[m\n\x1b[32m+\x1b[m\x1b[32mnew\x1b[m\n");
    for i in 41..=80 {
        let _ = writeln!(ambiguous_80, " line_{i:02}\x1b[m");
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
        let _ = write!(uncolored_crlf_80, " line_{i:02}\r\n");
    }
    uncolored_crlf_80.push_str("-old\r\n+new   \r\n");
    for i in 41..=80 {
        let _ = write!(uncolored_crlf_80, " line_{i:02}\r\n");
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
        diff = colored_git_diff(80)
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
fn unterminated_colored_hunks_fail_open_while_complete_format_patch_eof_footers_work() {
    let store = InMemoryStore::new();

    // Truncating a colored Git `+` line right after the internal sign-split reset
    // (`\x1b[32m+\x1b[m`, missing `\x1b[32mnew\x1b[m\n`) must fail open instead of
    // rendering a bogus empty `+` addition.
    let truncated_after_sign_split = concat!(
        "\x1b[1mdiff --git a/f b/f\x1b[m\n",
        "\x1b[1mindex 111..222 100644\x1b[m\n",
        "\x1b[1m--- a/f\x1b[m\n",
        "\x1b[1m+++ b/f\x1b[m\n",
        "\x1b[36m@@ -1 +1 @@\x1b[m\n",
        "\x1b[31m-old\x1b[m\n",
        "\x1b[32m+\x1b[m",
    );
    let out = DiffCompressor.compress(truncated_after_sign_split, Some(&store));
    assert_eq!(out.output, truncated_after_sign_split);
    assert!(out.operations.is_empty());

    // Any unterminated final content line in unified or combined hunks fails open,
    // even when ending with `\x1b[m`.
    let colored = colored_git_diff(80);
    let trimmed_colored = colored.trim_end_matches('\n');
    let out_trimmed = DiffCompressor.compress(trimmed_colored, Some(&store));
    assert_eq!(out_trimmed.output, trimmed_colored);
    assert!(out_trimmed.operations.is_empty());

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
    assert_eq!(store.len(), 0);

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
