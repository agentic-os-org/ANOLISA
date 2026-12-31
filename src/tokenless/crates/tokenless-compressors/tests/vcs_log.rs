use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

use tokenless_ccr::{InMemoryStore, RecoveryMethod, StashError, StashStore, StashWrite};
use tokenless_compressors::{Recoverability, VcsLogCompressor, VcsLogOperation};

struct FailingStore {
    calls: AtomicUsize,
    fail: AtomicBool,
}

impl FailingStore {
    fn new() -> Self {
        Self {
            calls: AtomicUsize::new(0),
            fail: AtomicBool::new(true),
        }
    }
}

impl StashStore for FailingStore {
    fn stash(&self, _content: &str) -> Result<StashWrite, StashError> {
        self.calls.fetch_add(1, Ordering::Relaxed);
        if self.fail.load(Ordering::Relaxed) {
            return Err(StashError::Backend("simulated stash failure".to_owned()));
        }
        Ok(StashWrite {
            key: "0123456789abcdef01234567".to_owned(),
            generation: 1,
            created: true,
            previous_generation: None,
        })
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

fn sample_commit(
    sha: &str,
    decorations: &str,
    author: &str,
    date: &str,
    subject: &str,
    body: &[&str],
    stat: Option<&str>,
) -> String {
    let mut out = format!("commit {sha}{decorations}\nAuthor: {author}\nDate:   {date}\n\n");
    out.push_str(&format!("    {subject}\n"));
    for line in body {
        if line.is_empty() {
            out.push_str("    \n");
        } else {
            out.push_str(&format!("    {line}\n"));
        }
    }
    if let Some(stat_block) = stat {
        out.push('\n');
        out.push_str(stat_block);
    }
    out
}

fn make_long_body() -> Vec<&'static str> {
    vec![
        "",
        "This commit refactors the parser to validate every header and file entry",
        "in a single bounded pass without allocating intermediate line buffers.",
        "",
        "All regression fixtures cover colored outputs, CRLF line endings, binary",
        "stat deltas, renames, and host-trimmed EOF without trailing newlines.",
        "",
        "Fixes: 18c436aa652c38de97c8c362b5339862dfc8db61 (\"fix(sec-core): scan shell\")",
        "Fixes #3503",
        "Fixes a race condition in the prose body that should still fold.",
        "Assisted-by: Antigravity",
        "Signed-off-by: Alice Developer <alice@example.com>",
    ]
}

fn make_multi_commit_log(
    count: usize,
    same_author: bool,
    same_day: bool,
    with_stat: bool,
) -> String {
    let mut parts = Vec::with_capacity(count);
    let body = make_long_body();
    for i in 0..count {
        let sha = format!("{i:040x}");
        let decorations = if i == 0 { " (HEAD -> main)" } else { "" };
        let author = if same_author {
            "Alice Developer <alice@example.com>".to_owned()
        } else {
            format!("Dev {i} <dev{i}@example.com>")
        };
        let date = if same_day {
            format!("Tue Dec 8 {:02}:15:00 2026 +0800", 10 + (i % 10))
        } else {
            format!("Tue Dec {} 14:51:40 2026 +0800", 1 + (i % 20))
        };
        let subject = format!("feat(tokenless): commit entry number {i}");
        let stat = with_stat.then_some(
            " .../crates/tokenless-compressors/src/vcs/log.rs       | 92 +++++++++++++++++++---\n\
             \x20.../crates/tokenless-compressors/src/vcs/log/parse.rs | 40 ++++++++++\n\
             \x202 files changed, 119 insertions(+), 13 deletions(-)\n",
        );
        parts.push(sample_commit(
            &sha,
            decorations,
            &author,
            &date,
            &subject,
            &body,
            stat,
        ));
    }
    parts.join("\n")
}

#[test]
fn small_and_medium_logs_up_to_ten_commits_use_stage1_lossless_with_zero_stash() {
    let input = make_multi_commit_log(10, true, false, true);
    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert_eq!(outcome.operations, [VcsLogOperation::Reduction]);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(store.len(), 0);
    assert!(outcome.output.len() < input.len());

    // Stage 1 preserves full 40-char SHA, email, full date string, full body,
    // all trailers, and full `--stat` bars verbatim.
    assert!(
        outcome
            .output
            .contains("commit 0000000000000000000000000000000000000000 (HEAD -> main)")
    );
    assert!(
        outcome
            .output
            .contains("Alice Developer <alice@example.com>")
    );
    assert!(outcome.output.contains("Tue Dec 1 14:51:40 2026 +0800"));
    assert!(outcome.output.contains("This commit refactors the parser"));
    assert!(
        outcome
            .output
            .contains("Signed-off-by: Alice Developer <alice@example.com>")
    );
    assert!(
        outcome.output.contains(
            ".../crates/tokenless-compressors/src/vcs/log.rs | 92 +++++++++++++++++++---"
        )
    );
    assert!(
        outcome
            .output
            .contains("2 files changed, 119 insertions(+), 13 deletions(-)")
    );
    assert!(!outcome.output.contains("tokenless retrieve"));
}

#[test]
fn large_log_over_threshold_uses_stage2_with_full_shas_and_stat_filenames() {
    let input = make_multi_commit_log(12, false, false, true);
    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert_eq!(outcome.operations, [VcsLogOperation::Reduction]);
    assert_eq!(outcome.stash_writes.len(), 1);
    assert_eq!(store.len(), 1);
    assert!(outcome.output.len() < input.len() / 2);

    // Recovery instruction and notice present; stashed raw payload is byte-exact.
    let key = &outcome.stash_writes[0].key;
    assert!(outcome.output.contains(key));
    assert_eq!(
        store.retrieve(key).unwrap().as_deref(),
        Some(input.as_str())
    );

    // Stage 2 preserves full 40-char SHAs verbatim (no abbreviation).
    assert!(
        outcome
            .output
            .contains("0000000000000000000000000000000000000000 (HEAD -> main)")
    );
    assert!(
        outcome
            .output
            .contains("000000000000000000000000000000000000000b ")
    );

    // Subject + key trailers (both colon and GitHub `#issue` forms) kept; prose & boilerplate omitted.
    assert!(
        outcome
            .output
            .contains("feat(tokenless): commit entry number 0")
    );
    assert!(outcome.output.contains("  Fixes #3503"));
    assert!(!outcome.output.contains("Fixes a race condition"));
    assert!(
        outcome
            .output
            .contains("  Fixes: 18c436aa652c38de97c8c362b5339862dfc8db61")
    );
    assert!(!outcome.output.contains("This commit refactors the parser"));
    assert!(!outcome.output.contains("Signed-off-by:"));
    assert!(!outcome.output.contains("Assisted-by:"));

    // All `--stat` filenames and counts are preserved while padding and `+++---` bars are removed.
    assert!(outcome.output.contains("[2 files, +119/-13]"));
    assert!(
        outcome
            .output
            .contains(".../crates/tokenless-compressors/src/vcs/log.rs (92)")
    );
    assert!(
        outcome
            .output
            .contains(".../crates/tokenless-compressors/src/vcs/log/parse.rs (40)")
    );
    assert!(!outcome.output.contains("+++++++++++++++++++"));
    assert!(!outcome.output.contains("Merge parents"));
}

#[test]
fn stage2_preserves_native_merge_header_and_notes_merge_parents_in_banner() {
    let body = make_long_body();
    let mut parts = Vec::new();
    for i in 0..12 {
        let sha = format!("{i:040x}");
        let merge_line = if i == 0 {
            "Merge: d04a0c15 bfc8f983\n"
        } else {
            ""
        };
        let mut entry = format!(
            "commit {sha}\n{merge_line}Author: Alice <a@example.com>\nDate:   Tue Dec {} 12:00:00 2026 +0800\n\n    commit {i}\n",
            1 + i
        );
        for line in &body {
            if line.is_empty() {
                entry.push_str("    \n");
            } else {
                entry.push_str(&format!("    {line}\n"));
            }
        }
        parts.push(entry);
    }
    let input = parts.join("\n");
    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert!(
        outcome
            .output
            .contains("prose bodies, author emails, and boilerplate trailers")
    );
    assert!(
        outcome.output.contains(
            "all commits, full SHAs, Merge parents, timestamps (minute+offset), subjects"
        )
    );
    assert!(outcome.output.contains("\n  Merge: d04a0c15 bfc8f983\n"));
    assert!(!outcome.output.contains("(merge d04a0c15"));
}

#[test]
fn stage2_keeps_repository_qualified_issues_and_urls_without_matching_prose() {
    let mut input = make_multi_commit_log(12, true, true, false);
    input.push_str(concat!(
        "    Fixes example-org/other_repo#123\n",
        "    CLOSED example-org/docs.en#456,\n",
        "      resolves #789\n",
        "    Resolve https://github.com/example-org/app/issues/42\n",
        "    Fixes config/file#section in the manual\n",
        "    Close config/file#1.2.3\n",
        "    Resolve config/file#123/README.md\n",
    ));
    let store = InMemoryStore::new();
    let outcome = VcsLogCompressor.compress(&input, Some(&store));

    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    for line in [
        "Fixes example-org/other_repo#123",
        "CLOSED example-org/docs.en#456, resolves #789",
        "Resolve https://github.com/example-org/app/issues/42",
    ] {
        assert!(outcome.output.contains(&format!("\n  {line}\n")), "{line}");
    }
    assert_eq!(outcome.output.matches("\n  Fixes #3503\n").count(), 12);
    assert!(!outcome.output.contains("config/file#"));
    assert!(!outcome.output.contains("Fixes a race condition"));
}

#[test]
fn stage2_keeps_the_parent_of_a_merge_revert() {
    let merge = "a".repeat(40);
    let parent = "b".repeat(40);
    let body = [
        format!("This reverts commit {merge}, reversing"),
        format!("changes made to {parent}."),
        "This reverts commit abc1234 (Merge topic, 2026-12-08), reversing".into(),
        "changes made to def5678 (Parent, 2026-12-07).".into(),
        format!("This reverts commit {merge}."),
        "changes made to the release notes.".into(),
        format!("This reverts commit {merge}, reversing"),
        "changes made to an unrelated file.".into(),
        "Fixes #3503".into(),
    ]
    .join("\n    ");
    let input = make_multi_commit_log(12, true, true, false).replacen("Fixes #3503", &body, 1);
    let store = InMemoryStore::new();
    let result = VcsLogCompressor.compress(&input, Some(&store));
    assert_eq!(result.recoverability, Recoverability::Retrievable);
    assert_eq!(
        store.retrieve(&result.stash_writes[0].key).unwrap(),
        Some(input)
    );
    assert!(result.output.contains(&format!(
        "\n  This reverts commit {merge}, reversing changes made to {parent}.\n"
    )));
    assert!(result.output.contains(
        "This reverts commit abc1234 (Merge topic, 2026-12-08), reversing changes made to def5678 (Parent, 2026-12-07)."
    ));
    assert!(
        result
            .output
            .contains(&format!("\n  This reverts commit {merge}.\n"))
    );
    assert!(!result.output.contains("changes made to the release notes"));
    assert!(!result.output.contains("changes made to an unrelated file"));
    assert_eq!(result.output.matches("\n  Fixes #3503\n").count(), 12);
}

#[test]
fn stage2_unfolds_multiline_subjects_and_wrapped_key_trailers() {
    let mut parts = Vec::new();
    for i in 0..12 {
        let sha = format!("{i:040x}");
        let entry = format!(
            concat!(
                "commit {sha}\n",
                "Author: Alice Developer <alice@example.com>\n",
                "Date:   Thu Dec {day} 15:16:53 2026 +0800\n",
                "\n",
                "    Update settings {i}\n",
                "    without restarting the service\n",
                "    \n",
                "    Detailed rationale paragraph explaining the behavioral boundary\n",
                "    and why callers should not lose qualification from wrapped lines.\n",
                "    Another prose paragraph ensures Stage 2 crosses the token floor.\n",
                "    \n",
                "    Fixes: #123\n",
                "      and #456\n",
                "    Fixes: 88c2db4e887c9c25c77df0140edf889180dc684f\n",
                "      (\"fix(cosh-ng): localize zh-CN /help group titles and /agent summary\")\n",
                "    (cherry picked from commit 11223344556677889900aabbccddeeff00112233)\n",
                "    Reviewed-by: Bob Reviewer <bob@example.test>\n",
                "    Acked-by: Carol Maintainer <carol@example.test>\n",
                "    Tested-by: Dave Tester <dave@example.test>\n",
                "    Reported-by: Eve Reporter <eve@example.test>\n",
                "    Suggested-by: Frank Advisor <frank@example.test>\n",
                "    Reverted-by: Grace Ops <grace@example.test>\n",
                "    Signed-off-by: Alice Developer <alice@example.com>\n",
            ),
            sha = sha,
            i = i,
            day = 1 + i,
        );
        parts.push(entry);
    }
    let input = parts.join("\n");
    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert!(
        outcome
            .output
            .contains(": Update settings 0 without restarting the service\n")
    );
    assert!(outcome.output.contains("\n  Fixes: #123 and #456\n"));
    assert!(outcome.output.contains(
        "\n  Fixes: 88c2db4e887c9c25c77df0140edf889180dc684f (\"fix(cosh-ng): localize zh-CN /help group titles and /agent summary\")\n"
    ));
    assert!(
        outcome
            .output
            .contains("\n  (cherry picked from commit 11223344556677889900aabbccddeeff00112233)\n")
    );
    assert!(
        outcome
            .output
            .contains("\n  Reviewed-by: Bob Reviewer <bob@example.test>\n")
    );
    assert!(
        outcome
            .output
            .contains("\n  Acked-by: Carol Maintainer <carol@example.test>\n")
    );
    assert!(
        outcome
            .output
            .contains("\n  Tested-by: Dave Tester <dave@example.test>\n")
    );
    assert!(
        outcome
            .output
            .contains("\n  Reported-by: Eve Reporter <eve@example.test>\n")
    );
    assert!(
        outcome
            .output
            .contains("\n  Suggested-by: Frank Advisor <frank@example.test>\n")
    );
    assert!(
        outcome
            .output
            .contains("\n  Reverted-by: Grace Ops <grace@example.test>\n")
    );
    assert!(!outcome.output.contains("Signed-off-by:"));
}

#[test]
fn stage2_preserves_full_and_fuller_identities_including_emails_and_offsets() {
    let body = make_long_body();
    // Same display name with distinct author and committer emails (`--format=fuller`).
    let fuller_input = (0..12)
        .map(|i| {
            let mut entry = format!(
                concat!(
                    "commit {i:040x}\n",
                    "Author:     Dev SameName <dev-work@example.com>\n",
                    "AuthorDate: Sun Nov {aday} 13:40:37 2026 +0800\n",
                    "Commit:     Dev SameName <dev-noreply@example.test>\n",
                    "CommitDate: Fri Dec {cday} 16:41:18 2026 -0500\n",
                    "\n",
                    "    fix(anolisa): retain doctor recovery prefixes {i}\n",
                ),
                i = i,
                aday = 10 + i,
                cday = 1 + i,
            );
            for line in &body {
                if line.is_empty() {
                    entry.push_str("    \n");
                } else {
                    entry.push_str(&format!("    {line}\n"));
                }
            }
            entry
        })
        .collect::<Vec<_>>()
        .join("\n");

    let store = InMemoryStore::new();
    let fuller = VcsLogCompressor.compress_with_recovery(
        &fuller_input,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(fuller.recoverability, Recoverability::Retrievable);
    assert!(fuller.output.contains(
        "all commits, full SHAs, full author/committer identities, timestamps (minute+offset), subjects"
    ));
    assert!(!fuller.output.contains("author emails"));
    assert!(
        fuller
            .output
            .contains("Author: Dev SameName <dev-work@example.com>\n")
    );
    assert!(
        fuller
            .output
            .contains("2026-11-10 13:40+0800: fix(anolisa):")
    );
    assert!(
        fuller.output.contains(
            "\n  Commit: Dev SameName <dev-noreply@example.test> 2026-12-01 16:41-0500\n"
        )
    );

    let full_input = (0..12)
        .map(|i| {
            let mut entry = format!(
                concat!(
                    "commit {i:040x}\n",
                    "Author: Author One <author-{i}@example.com>\n",
                    "Commit: Maintainer Bot <maintainer@example.test>\n",
                    "\n",
                    "    fix(anolisa): full format entry {i}\n",
                ),
                i = i,
            );
            for line in &body {
                if line.is_empty() {
                    entry.push_str("    \n");
                } else {
                    entry.push_str(&format!("    {line}\n"));
                }
            }
            entry
        })
        .collect::<Vec<_>>()
        .join("\n");
    let full =
        VcsLogCompressor.compress_with_recovery(&full_input, Some(&store), &RecoveryMethod::Shell);
    assert_eq!(full.recoverability, Recoverability::Retrievable);
    assert!(
        full.output
            .contains(", full author/committer identities, subjects")
    );
    assert!(
        full.output
            .contains("Author One <author-0@example.com>: fix(anolisa): full format entry 0\n")
    );
    assert!(
        full.output
            .contains("\n  Commit: Maintainer Bot <maintainer@example.test>\n")
    );
}

#[test]
fn stage2_preserves_utc_offsets_across_mixed_timezones_and_iso_strict() {
    let body = make_long_body();
    let default_mixed = (0..14)
        .map(|i| {
            let tz = if i % 2 == 0 { "+0800" } else { "-0500" };
            let date = format!("Fri Dec 11 09:{i:02}:30 2026 {tz}");
            sample_commit(
                &format!("{i:040x}"),
                "",
                "Alice Developer <alice@example.com>",
                &date,
                &format!("mixed tz commit {i}"),
                &body,
                None,
            )
        })
        .collect::<Vec<_>>()
        .join("\n");

    let store = InMemoryStore::new();
    let out_default = VcsLogCompressor.compress_with_recovery(
        &default_mixed,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(out_default.recoverability, Recoverability::Retrievable);
    assert!(
        out_default
            .output
            .contains("2026-12-11 09:00+0800: mixed tz commit 0\n")
    );
    assert!(
        out_default
            .output
            .contains("2026-12-11 09:01-0500: mixed tz commit 1\n")
    );

    let iso_strict_mixed = (0..14)
        .map(|i| {
            let tz = match i % 3 {
                0 => "+08:00",
                1 => "-05:00",
                _ => "Z",
            };
            let date = format!("2026-12-11T09:{i:02}:00{tz}");
            sample_commit(
                &format!("{i:040x}"),
                "",
                "Alice Developer <alice@example.com>",
                &date,
                &format!("iso strict commit {i}"),
                &body,
                None,
            )
        })
        .collect::<Vec<_>>()
        .join("\n");

    let out_iso = VcsLogCompressor.compress_with_recovery(
        &iso_strict_mixed,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(out_iso.recoverability, Recoverability::Retrievable);
    assert!(
        out_iso
            .output
            .contains("2026-12-11 09:00+0800: iso strict commit 0\n")
    );
    assert!(
        out_iso
            .output
            .contains("2026-12-11 09:01-0500: iso strict commit 1\n")
    );
    assert!(
        out_iso
            .output
            .contains("2026-12-11 09:02Z: iso strict commit 2\n")
    );
}

#[test]
fn stage2_hoists_single_author_and_preserves_time_and_offset() {
    let input = make_multi_commit_log(12, true, true, false);
    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert!(outcome.output.contains("Author: Alice Developer\n"));
    assert!(
        outcome
            .output
            .contains("2026-12-08 10:15+0800: feat(tokenless): commit entry number 0")
    );
    assert!(
        outcome
            .output
            .contains("2026-12-08 15:15+0800: feat(tokenless): commit entry number 5")
    );
    assert!(!outcome.output.contains("<alice@example.com>"));
    assert!(outcome.output.contains("author emails"));
}

#[test]
fn stage2_skips_compact_logs_below_token_floor_or_savings_floor() {
    // 12 short 1-line-subject commits (like `flask --stat -n 12`): under 1,500
    // Stage 1 tokens -> stays Stage 1 lossless with zero Stash.
    let compact_12 = (0..12)
        .map(|i| {
            format!(
                "commit {i:040x}\nAuthor: Alice <a@example.com>\nDate:   Tue Dec {} 12:00:00 2026 +0800\n\n    tiny subject {i}\n\n src/app.py | 4 ++--\n 1 file changed, 2 insertions(+), 2 deletions(-)\n",
                1 + i
            )
        })
        .collect::<Vec<_>>()
        .join("\n");
    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&compact_12, Some(&store), &RecoveryMethod::Shell);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(store.len(), 0);

    // 30 subject-only commits with >= 1,500 Stage 1 tokens but < 500 extra
    // Stage 2 savings -> stays Stage 1 lossless with zero Stash.
    let marginal_30 = (0..30)
        .map(|i| {
            format!(
                "commit {i:040x}\nAuthor: Dev {i:02} <dev{i:02}@example.com>\nDate:   Tue Dec {} 12:00:00 2026 +0800\n\n    subject line carrying enough context to exceed the Stage 1 token floor #{i:02}\n",
                1 + (i % 20)
            )
        })
        .collect::<Vec<_>>()
        .join("\n");
    let outcome2 =
        VcsLogCompressor.compress_with_recovery(&marginal_30, Some(&store), &RecoveryMethod::Shell);
    assert_eq!(outcome2.recoverability, Recoverability::Lossless);
    assert!(outcome2.stash_writes.is_empty());
    assert_eq!(store.len(), 0);
}

#[test]
fn lossless_only_or_missing_stash_falls_back_to_stage1_even_above_threshold() {
    let input = make_multi_commit_log(12, true, false, false);
    let store = InMemoryStore::new();

    for (stash, recovery) in [
        (None, RecoveryMethod::Shell),
        (Some(&store as &dyn StashStore), RecoveryMethod::None),
    ] {
        let outcome = VcsLogCompressor.compress_with_recovery(&input, stash, &recovery);
        assert_eq!(outcome.recoverability, Recoverability::Lossless);
        assert!(outcome.stash_writes.is_empty());
        assert!(
            outcome
                .output
                .contains("0000000000000000000000000000000000000000")
        );
        assert!(outcome.output.contains("This commit refactors the parser"));
    }
    assert_eq!(store.len(), 0);
}

#[test]
fn stash_failure_degrades_to_stage1_and_counts_stash_error() {
    let input = make_multi_commit_log(12, true, false, false);
    let store = FailingStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert_eq!(outcome.metrics.stash_errors, 1);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(store.calls.load(Ordering::Relaxed), 1);
    assert!(outcome.output.len() < input.len());
}

#[test]
fn marginal_short_format_log_skips_stash_and_falls_back_to_stage1() {
    let input = (0..12)
        .map(|i| {
            format!("commit {i:040x}\nAuthor: Alice <a@example.com>\n\n    tiny subject {i}\n")
        })
        .collect::<Vec<_>>()
        .join("\n");
    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert_eq!(store.len(), 0);
}

#[test]
fn handles_colored_output_crlf_and_host_trimmed_eof() {
    let input = concat!(
        "\x1b[33mcommit 640d226c932ccd7921788bfa59a698e9b1687a22\x1b[m\x1b[33m (\x1b[m\x1b[1;36mHEAD\x1b[m\x1b[33m -> \x1b[m\x1b[1;32mmain\x1b[m\x1b[33m)\x1b[m\r\n",
        "Author: Alice Example <alice@example.com>\r\n",
        "Date:   Tue Dec 8 14:51:40 2026 +0800\r\n",
        "\r\n",
        "    fix(sec-core): keep hits for large Python scans\r\n",
        "    \r\n",
        "    Detailed explanation body line.\r\n",
        "\r\n",
        " .../src/extractor.rs | 92 \x1b[32m+++++++++++++++++++\x1b[m\x1b[31m---\x1b[m\r\n",
        " 1 file changed, 80 insertions(+), 12 deletions(-)"
    );
    assert!(VcsLogCompressor::detect(input));
    let outcome = VcsLogCompressor.compress(input, None);

    assert_eq!(
        outcome.operations,
        [VcsLogOperation::TerminalCleanup, VcsLogOperation::Reduction]
    );
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(!outcome.output.contains('\x1b'));
    assert!(!outcome.output.ends_with('\n'));
    assert!(
        outcome
            .output
            .contains("commit 640d226c932ccd7921788bfa59a698e9b1687a22 (HEAD -> main)")
    );
    assert!(
        outcome
            .output
            .contains(".../src/extractor.rs | 92 +++++++++++++++++++---")
    );
}

#[test]
fn supports_full_fuller_merge_shortstat_numstat_name_status_and_binary_stat() {
    let fuller = concat!(
        "commit 895dbdde09517096f3a6573a5612a7509ec51b57\n",
        "Merge: 2d3f6f9ae c244cc8ca\n",
        "Author:     Alice <a@example.com>\n",
        "AuthorDate: Mon Jun 22 12:46:17 2026 +0800\n",
        "Commit:     GitHub <noreply@github.com>\n",
        "CommitDate: Mon Jun 22 12:46:17 2026 +0800\n",
        "\n",
        "    Merge pull request #1034 from org/branch\n",
        "\n",
        " docs/arch.png | Bin 0 -> 655861 bytes\n",
        " 1 file changed, 0 insertions(+), 0 deletions(-)\n",
        " create mode 100644 docs/arch.png\n"
    );
    assert!(VcsLogCompressor::detect(fuller));
    let outcome = VcsLogCompressor.compress(fuller, None);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.output.contains("Merge: 2d3f6f9ae c244cc8ca"));
    assert!(
        outcome
            .output
            .contains("Commit: GitHub <noreply@github.com>")
    );
    assert!(
        outcome
            .output
            .contains("docs/arch.png | Bin 0 -> 655861 bytes")
    );
    assert!(outcome.output.contains("create mode 100644 docs/arch.png"));

    let numstat = concat!(
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\n",
        "Author: Alice <a@example.com>\n",
        "Date:   Tue Dec 8 14:51:40 2026 +0800\n",
        "\n",
        "    feat: add diagram and code\n",
        "\n",
        "10\t2\tsrc/lib.rs\n",
        "-\t-\tdocs/arch.png\n"
    );
    assert!(VcsLogCompressor::detect(numstat));

    let name_status = concat!(
        "commit 092b5cf06003750d74158ac977a07aa50eb34b46\n",
        "Author: Alice <a@example.com>\n",
        "Date:   Mon Nov 9 01:30:07 2026 +0000\n",
        "\n",
        "    test: relocate helper\n",
        "\n",
        "M\tsrc/lib.rs\n",
        "R097\told/path.py\tnew/path.py\n"
    );
    assert!(VcsLogCompressor::detect(name_status));

    let shortstat = concat!(
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\n",
        "Author: Alice <a@example.com>\n",
        "Date:   Tue Dec 8 14:51:40 2026 +0800\n",
        "\n",
        "    fix: adjust counter\n",
        "\n",
        " 6 files changed, 406 insertions(+), 16 deletions(-)\n"
    );
    assert!(VcsLogCompressor::detect(shortstat));
}

#[test]
fn stage2_preserves_numstat_and_name_status_filenames() {
    let body = make_long_body();
    let numstat_log = (0..12)
        .map(|i| {
            sample_commit(
                &format!("{i:040x}"),
                "",
                "Alice <a@example.com>",
                &format!("2026-12-{:02} 10:00:00 +0800", 1 + i),
                &format!("change {i}"),
                &body,
                Some("12\t3\tsrc/main.rs\n-\t-\tassets/icon.png\n"),
            )
        })
        .collect::<Vec<_>>()
        .join("\n");
    let store = InMemoryStore::new();
    let out =
        VcsLogCompressor.compress_with_recovery(&numstat_log, Some(&store), &RecoveryMethod::Shell);
    assert_eq!(out.recoverability, Recoverability::Retrievable);
    assert!(
        out.output
            .contains("files: src/main.rs (+12/-3), assets/icon.png (Bin)")
    );

    let name_status_log = (0..12)
        .map(|i| {
            sample_commit(
                &format!("{i:040x}"),
                "",
                "Alice <a@example.com>",
                &format!("2026-12-{:02} 10:00:00 +0800", 1 + i),
                &format!("rename {i}"),
                &body,
                Some("M\tsrc/lib.rs\nR097\tsrc/old.rs\tsrc/new.rs\n"),
            )
        })
        .collect::<Vec<_>>()
        .join("\n");
    let out2 = VcsLogCompressor.compress_with_recovery(
        &name_status_log,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(out2.recoverability, Recoverability::Retrievable);
    assert!(
        out2.output
            .contains("files: M src/lib.rs, R097 src/old.rs -> src/new.rs")
    );
}

#[test]
fn rejects_unsupported_formats_and_compound_command_tails() {
    let cases = [
        // --graph
        "* commit 640d226c932ccd7921788bfa59a698e9b1687a22\n| Author: Alice <a@b.c>\n| Date:   Tue Dec 8 14:51:40 2026 +0800\n|\n|     subject\n",
        // --name-only (ambiguous with compound command tail)
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n\nsrc/main.rs\n",
        // compound command tail
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n\n   Compiling demo v0.1.0\n",
        // git log -p patch
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n\ndiff --git a/a.rs b/a.rs\n",
        // gpg signature block
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\ngpg: Signature made Tue Dec 8 14:51:40 2026\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n",
        // Notes: block
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n\nNotes:\n    custom note\n",
        // truncated --stat without closing summary line
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n\n src/lib.rs | 10 +++++-----\n",
        // annotated tag output
        "tag v1.0.0\nTagger: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\nRelease v1.0.0\n",
        // non-SGR escape sequence
        "\x1b]8;;https://example.com\x1b\\commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n",
        // --raw format
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n\n:100644 100644 1234567 89abcde M\tsrc/lib.rs\n",
        // NUL byte inside commit header decoration
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22 (HEAD\0)\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    subject\n",
        // NUL byte inside commit body after valid commit header
        "commit 640d226c932ccd7921788bfa59a698e9b1687a22\nAuthor: Alice <a@b.c>\nDate:   Tue Dec 8 14:51:40 2026 +0800\n\n    sub\0ject\n",
    ];

    for input in cases {
        assert!(!VcsLogCompressor::detect(input), "should reject: {input:?}");
        let out = VcsLogCompressor.compress(input, None);
        assert_eq!(out.output, input);
        assert!(out.operations.is_empty());
    }
}

#[test]
fn stage2_does_not_hoist_distinct_emails_sharing_display_name() {
    let body = make_long_body();
    let input = (0..14)
        .map(|i| {
            let email = if i < 9 {
                "same.name@corp.example.test"
            } else {
                "same.name@personal.example.test"
            };
            sample_commit(
                &format!("{i:040x}"),
                "",
                &format!("Same Name <{email}>"),
                &format!("Fri Dec 11 09:{:02}:00 2026 +0800", 10 + i),
                &format!("commit {i}"),
                &body,
                Some(" src/lib.rs | 4 ++--\n 1 file changed, 2 insertions(+), 2 deletions(-)\n"),
            )
        })
        .collect::<Vec<_>>()
        .join("\n");

    let store = InMemoryStore::new();
    let outcome =
        VcsLogCompressor.compress_with_recovery(&input, Some(&store), &RecoveryMethod::Shell);

    assert_eq!(outcome.recoverability, Recoverability::Retrievable);
    assert_eq!(outcome.stash_writes.len(), 1);
    assert_eq!(
        store
            .retrieve(&outcome.stash_writes[0].key)
            .unwrap()
            .as_deref(),
        Some(input.as_str())
    );
    assert!(
        !outcome.output.contains("\nAuthor: Same Name\n"),
        "distinct email identities sharing a display name must not hoist as a single author:\n{}",
        outcome.output
    );
    assert!(
        outcome.output.contains("author emails"),
        "Stage 2 banner must still disclose folded author emails:\n{}",
        outcome.output
    );
    assert!(
        outcome.output.contains(
            "0000000000000000000000000000000000000000 2026-12-11 09:10+0800 Same Name: commit 0"
        ),
        "mixed identities should keep per-commit display labels:\n{}",
        outcome.output
    );

    // Control case: identical full author strings still hoist the display name.
    let single_identity_input = (0..14)
        .map(|i| {
            sample_commit(
                &format!("{i:040x}"),
                "",
                "Same Name <same.name@corp.example.test>",
                &format!("Fri Dec 11 09:{:02}:00 2026 +0800", 10 + i),
                &format!("commit {i}"),
                &body,
                Some(" src/lib.rs | 4 ++--\n 1 file changed, 2 insertions(+), 2 deletions(-)\n"),
            )
        })
        .collect::<Vec<_>>()
        .join("\n");
    let single_out = VcsLogCompressor.compress_with_recovery(
        &single_identity_input,
        Some(&store),
        &RecoveryMethod::Shell,
    );
    assert_eq!(single_out.recoverability, Recoverability::Retrievable);
    assert!(
        single_out.output.contains("\nAuthor: Same Name\n"),
        "identical raw author identities should still hoist the display name:\n{}",
        single_out.output
    );
}
