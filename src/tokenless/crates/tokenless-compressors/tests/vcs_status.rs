//! Integration tests for lossless Stage 1 `git status` compression.

use tokenless_compressors::{Recoverability, VcsStatusCompressor, VcsStatusOperation};
use tokenless_protocol::estimate_tokens;

#[test]
fn compacts_full_matrix_with_prefix_sharing_and_special_paths() {
    let input = "\
On branch feat/tokenless/vcs-status-stage1
Your branch is ahead of 'origin/main' by 2 commits.
  (use \"git push\" to publish your local commits)

Changes to be committed:
  (use \"git restore --staged <file>...\" to unstage)
\tnew file:   crates/tokenless-compressors/src/vcs/status.rs
\tcopied:     crates/tokenless-compressors/src/vcs/diff.rs -> crates/tokenless-compressors/src/vcs/diff_backup.rs
\tmodified:   crates/tokenless-compressors/src/vcs.rs
\trenamed:    old_doc.md -> docs/new_doc.md
\ttypechange: scripts/run_link
\tmodified:   \"\\344\\270\\255\\346\\226\\207\\346\\226\\207\\344\\273\\266.txt\"

Changes not staged for commit:
  (use \"git add/rm <file>...\" to update what will be committed)
  (use \"git restore <file>...\" to discard changes in working directory)
\tmodified:   crates/tokenless-runtime/src/entry.rs
\tmodified:   crates/tokenless-runtime/src/lib.rs
\tmodified:   crates/tokenless-runtime/src/tests.rs
\tdeleted:    crates/tokenless-runtime/src/obsolete.rs
\tmodified:   dir with spaces/file,a.txt

Untracked files:
  (use \"git add <file>...\" to include in what will be committed)
\tcrates/tokenless-compressors/tests/fixtures/a.txt
\tcrates/tokenless-compressors/tests/fixtures/b.txt
\tcrates/tokenless-compressors/tests/fixtures/c.txt
\ttmp_notes/

Ignored files:
  (use \"git add -f <file>...\" to include in what will be committed)
\ttarget/cache/a.bin
\ttarget/cache/b.bin
\ttarget/cache/c.bin

Your stash currently has 2 entries
";

    let outcome = VcsStatusCompressor.compress(input);
    assert_eq!(outcome.operations, [VcsStatusOperation::Reduction]);
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert!(outcome.output.len() < input.len());
    assert!(estimate_tokens(&outcome.output) < estimate_tokens(input));

    let expected = "\
On branch feat/tokenless/vcs-status-stage1
Your branch is ahead of 'origin/main' by 2 commits.
Staged:
A crates/tokenless-compressors/src/vcs/status.rs
C crates/tokenless-compressors/src/vcs/diff.rs -> crates/tokenless-compressors/src/vcs/diff_backup.rs
M crates/tokenless-compressors/src/vcs.rs
R old_doc.md -> docs/new_doc.md
T scripts/run_link
M \"\\344\\270\\255\\346\\226\\207\\346\\226\\207\\344\\273\\266.txt\"
Unstaged:
M crates/tokenless-runtime/src/{entry.rs,lib.rs,tests.rs}
D crates/tokenless-runtime/src/obsolete.rs
M dir with spaces/file,a.txt
Untracked:
crates/tokenless-compressors/tests/fixtures/{a.txt,b.txt,c.txt}
tmp_notes/
Ignored:
target/cache/{a.bin,b.bin,c.bin}
Your stash currently has 2 entries
";
    assert_eq!(outcome.output, expected);
}

#[test]
fn preserves_unmerged_conflict_descriptions_verbatim_without_grouping() {
    let input = "\
On branch feat
You have unmerged paths.
  (fix conflicts and run \"git commit\")
  (use \"git merge --abort\" to abort the merge)

Unmerged paths:
  (use \"git add/rm <file>...\" as appropriate to mark resolution)
\tboth added:      src/conflict/a.rs
\tboth modified:   src/conflict/b.rs
\tboth modified:   src/conflict/c.rs
\tboth modified:   src/conflict/d.rs
\tboth deleted:    src/conflict/e.rs
\tdeleted by us:   src/conflict/f.rs
\tdeleted by them: src/conflict/g.rs
\tadded by us:     src/conflict/h.rs
\tadded by them:   src/conflict/i.rs

no changes added to commit (use \"git add\" and/or \"git commit -a\")
";

    let outcome = VcsStatusCompressor.compress(input);
    assert_eq!(outcome.operations, [VcsStatusOperation::Reduction]);
    assert_eq!(
        outcome.output,
        "\
On branch feat
You have unmerged paths.
Unmerged:
both added: src/conflict/a.rs
both modified: src/conflict/b.rs
both modified: src/conflict/c.rs
both modified: src/conflict/d.rs
both deleted: src/conflict/e.rs
deleted by us: src/conflict/f.rs
deleted by them: src/conflict/g.rs
added by us: src/conflict/h.rs
added by them: src/conflict/i.rs
"
    );
}

#[test]
fn handles_real_colored_git_status_including_midline_resets_and_submodules() {
    // Matches exact byte layout emitted by `git -c color.status=always status`:
    // leading `\t` precedes `\x1b[32m`/`\x1b[31m`, and submodule / detached-HEAD /
    // rebase lines reset SGR mid-line before trailing annotations or commit SHAs.
    let input = "\
\x1b[31minteractive rebase in progress; onto \x1b[m97a2b9c
Last command done (1 command done):
   pick b1cc644 # feat side
No commands remaining.
You are currently rebasing branch 'feat' on '97a2b9c'.
  (fix conflicts and then run \"git rebase --continue\")
  (use \"git rebase --skip\" to skip this patch)
  (use \"git rebase --abort\" to check out the original branch)

Changes to be committed:
  (use \"git restore --staged <file>...\" to unstage)
\t\x1b[32mmodified:   src/a.rs\x1b[m

Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
  (use \"git restore <file>...\" to discard changes in working directory)
  (commit or discard the untracked or modified content in submodules)
\t\x1b[31mmodified:   deps/sub\x1b[m (new commits, modified content, untracked content)

Unmerged paths:
  (use \"git add/rm <file>...\" as appropriate to mark resolution)
\t\x1b[31mboth modified:   conflict.rs\x1b[m
";

    let outcome = VcsStatusCompressor.compress(input);
    assert_eq!(
        outcome.operations,
        [
            VcsStatusOperation::TerminalCleanup,
            VcsStatusOperation::Reduction,
        ]
    );
    assert_eq!(outcome.recoverability, Recoverability::Lossless);
    assert!(outcome.stash_writes.is_empty());
    assert!(!outcome.output.contains('\x1b'));
    assert_eq!(
        outcome.output,
        "\
interactive rebase in progress; onto 97a2b9c
Last command done (1 command done):
   pick b1cc644 # feat side
No commands remaining.
You are currently rebasing branch 'feat' on '97a2b9c'.
Staged:
M src/a.rs
Unstaged:
M deps/sub (new commits, modified content, untracked content)
Unmerged:
both modified: conflict.rs
"
    );
}

#[test]
fn colored_clean_detached_head_reports_terminal_cleanup_only() {
    let input = "\x1b[31mHEAD detached at \x1b[mb1cc644\nnothing to commit, working tree clean\n";
    let outcome = VcsStatusCompressor.compress(input);
    assert_eq!(outcome.operations, [VcsStatusOperation::TerminalCleanup]);
    assert_eq!(
        outcome.output,
        "HEAD detached at b1cc644\nnothing to commit, working tree clean\n"
    );
}

#[test]
fn handles_host_trimmed_eof_and_crlf_line_endings() {
    let base = "\
On branch main
Your branch and 'origin/main' have diverged,
and have 1 and 2 different commits each, respectively.
  (use \"git pull\" if you want to integrate the remote branch with yours)

Untracked files:
  (use \"git add <file>...\" to include in what will be committed)
\tnotes.txt

nothing added to commit but untracked files present (use \"git add\" to track)";

    let trimmed = VcsStatusCompressor.compress(base);
    assert_eq!(trimmed.operations, [VcsStatusOperation::Reduction]);
    assert!(!trimmed.output.ends_with('\n'));
    assert_eq!(
        trimmed.output,
        "\
On branch main
Your branch and 'origin/main' have diverged,
and have 1 and 2 different commits each, respectively.
Untracked:
notes.txt"
    );

    let crlf = format!("{}\r\n", base.replace('\n', "\r\n"));
    let crlf_out = VcsStatusCompressor.compress(&crlf);
    assert_eq!(crlf_out.operations, [VcsStatusOperation::Reduction]);
    assert!(crlf_out.output.ends_with('\n'));
    assert!(!crlf_out.output.contains('\r'));
    assert_eq!(crlf_out.output, format!("{}\n", trimmed.output));
}

#[test]
fn preserves_special_repo_states_clean_footers_and_multiline_advice() {
    let states = [
        (
            "\
On branch main

No commits yet

Changes to be committed:
  (use \"git rm --cached <file>...\" to unstage)
\tnew file:   init.txt
",
            "On branch main\nNo commits yet\nStaged:\nA init.txt\n",
        ),
        (
            "\
HEAD detached from b1cc644
You are currently bisecting, started from branch 'feat'.
  (use \"git bisect reset\" to get back to the original branch)

nothing to commit, working tree clean
",
            "HEAD detached from b1cc644\nYou are currently bisecting, started from branch 'feat'.\nnothing to commit, working tree clean\n",
        ),
        (
            "\
On branch feat
All conflicts fixed but you are still merging.
  (use \"git commit\" to conclude merge)

Changes to be committed:
\tmodified:   resolved.rs
",
            "On branch feat\nAll conflicts fixed but you are still merging.\nStaged:\nM resolved.rs\n",
        ),
        (
            "\
On branch feat
You are currently cherry-picking commit 97a2b9c.
  (fix conflicts and run \"git cherry-pick --continue\")
  (use \"git cherry-pick --skip\" to skip this patch)
  (use \"git cherry-pick --abort\" to cancel the cherry-pick operation)

Unmerged paths:
  (use \"git add/rm <file>...\" as appropriate to mark resolution)
\tboth modified:   a.rs
",
            "On branch feat\nYou are currently cherry-picking commit 97a2b9c.\nUnmerged:\nboth modified: a.rs\n",
        ),
        (
            "\
On branch feat
You are currently reverting commit 8a17027.
  (fix conflicts and run \"git revert --continue\")

Unmerged paths:
\tdeleted by them: b.rs
",
            "On branch feat\nYou are currently reverting commit 8a17027.\nUnmerged:\ndeleted by them: b.rs\n",
        ),
        (
            "\
rebase in progress; onto 53f1ed0
You are currently rebasing branch 'rb2' on '53f1ed0'.
  (fix conflicts and then run \"git rebase --continue\")

Unmerged paths:
\tboth modified:   a.txt
",
            "rebase in progress; onto 53f1ed0\nYou are currently rebasing branch 'rb2' on '53f1ed0'.\nUnmerged:\nboth modified: a.txt\n",
        ),
        (
            "\
interactive rebase in progress; onto a518344
Last commands done (2 commands done):
   pick 1111111 # first
   edit 2222222 # second
  (see more in file .git/rebase-merge/done)
Next command to do (1 remaining command):
   pick 3333333 # third
  (use \"git rebase --edit-todo\" to view and edit)
You are currently editing a commit while rebasing branch 'feat' on 'a518344'.
  (use \"git commit --amend\" to amend
   the current commit)

nothing to commit, working tree clean
",
            "\
interactive rebase in progress; onto a518344
Last commands done (2 commands done):
   pick 1111111 # first
   edit 2222222 # second
  (see more in file .git/rebase-merge/done)
Next command to do (1 remaining command):
   pick 3333333 # third
You are currently editing a commit while rebasing branch 'feat' on 'a518344'.
nothing to commit, working tree clean
",
        ),
        (
            "\
On branch temp
Your branch is based on 'origin/temp', but the upstream is gone.
  (use \"git branch --unset-upstream\" to fixup)

Untracked files not listed (use -u option to show untracked files)
",
            "\
On branch temp
Your branch is based on 'origin/temp', but the upstream is gone.
Untracked files not listed (use -u option to show untracked files)
",
        ),
        (
            "\
Not currently on any branch.
Changes to be committed:
  (use \"git restore --staged <file>...\" to unstage)
\tmodified:   x.rs
",
            "Not currently on any branch.\nStaged:\nM x.rs\n",
        ),
    ];

    for (input, expected) in states {
        let outcome = VcsStatusCompressor.compress(input);
        assert_eq!(
            outcome.operations,
            [VcsStatusOperation::Reduction],
            "{input}"
        );
        assert_eq!(outcome.output, expected, "{input}");
    }
}

#[test]
fn prefix_sharing_groups_interleaved_codes_and_skips_unsafe_or_small_groups() {
    let input = "\
On branch main
Changes to be committed:
  (use \"git restore --staged <file>...\" to unstage)
\tmodified:   pkg/a.rs
\tnew file:   pkg/b.rs
\tmodified:   pkg/c.rs
\tmodified:   pkg/d.rs
\tmodified:   two/x.rs
\tmodified:   two/y.rs
\tmodified:   sub/mod1 (new commits)
\tmodified:   sub/mod2 (new commits)
\tmodified:   sub/mod3 (new commits)
\tmodified:   unsafe/a,b.rs
\tmodified:   unsafe/c:d.rs
\tmodified:   unsafe/e{f}.rs
\trenamed:    ren/a.rs -> ren/a2.rs
\trenamed:    ren/b.rs -> ren/b2.rs
\trenamed:    ren/c.rs -> ren/c2.rs

Untracked files:
  (use \"git add <file>...\" to include in what will be committed)
\tdirs/one/
\tdirs/two/
\tdirs/three/
\troot_a.txt
\troot_b.txt
\troot_c.txt
";

    let outcome = VcsStatusCompressor.compress(input);
    assert_eq!(outcome.operations, [VcsStatusOperation::Reduction]);
    assert_eq!(
        outcome.output,
        "\
On branch main
Staged:
M pkg/{a.rs,c.rs,d.rs}
A pkg/b.rs
M two/x.rs
M two/y.rs
M sub/mod1 (new commits)
M sub/mod2 (new commits)
M sub/mod3 (new commits)
M unsafe/a,b.rs
M unsafe/c:d.rs
M unsafe/e{f}.rs
R ren/a.rs -> ren/a2.rs
R ren/b.rs -> ren/b2.rs
R ren/c.rs -> ren/c2.rs
Untracked:
dirs/{one/,two/,three/}
root_a.txt
root_b.txt
root_c.txt
"
    );
}

#[test]
fn fails_open_on_non_status_porcelain_non_english_verbose_and_malformed_inputs() {
    let invalid_cases = [
        "",
        "On branch main\n",
        "On branch main, we decided to ship tomorrow.\nChanges to be committed:\n\tmodified:   a.rs\n",
        "## main...origin/main\n M src/lib.rs\n?? untracked.txt\n",
        " M src/lib.rs\n?? untracked.txt\n",
        "位于分支 main\n您的分支与上游分支 'origin/main' 一致。\n\n无文件要提交，干净的工作区\n",
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n\tmodified:   a.rs\n\ndiff --git a/a.rs b/a.rs\n--- a/a.rs\n+++ b/a.rs\n@@ -1 +1 @@\n-old\n+new\n",
        "On branch main\nChanges to be committed:\n\tmodified:   a.rs\n\nextra trailing command output\n",
        "On branch main\nChanges to be committed:\n\tmodified:   a.rs\n\nOn branch main\nChanges to be committed:\n\tmodified:   b.rs\n",
        "On branch main\nChanges to be committed:\n\tmodified:   a.rs\n\nChanges to be committed:\n\tmodified:   b.rs\n",
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n",
        "On branch main\nChanges to be committed:\n\trenamed:    missing_arrow.rs\n",
        "On branch main\nChanges to be committed:\n\tmodified: wrong_column_padding.rs\n",
        "On branch main\nUnmerged paths:\n\tmodified:   not_a_conflict_label.rs\n",
        "On branch main\n\x1b[2KChanges to be committed:\n\tmodified:   a.rs\n",
        "On branch main\n\x1b[32Changes to be committed:\n\tmodified:   a.rs\n",
        "On branch main\nChanges to be committed:\n\tmodified:   a\rb.rs\n",
        "On branch main\nChanges to be committed:\n\tmodified:   a\0b.rs\n",
        "On branch main\nYour branch and 'origin/main' have diverged,\n\nnothing to commit, working tree clean\n",
        "On branch main\nChanges to be committed:\n\tmodified:   a.rs\n\nnothing to commit, working tree clean\n",
        "On branch main\nYour stash currently has two entries\n",
    ];

    for input in invalid_cases {
        let outcome = VcsStatusCompressor.compress(input);
        assert!(outcome.operations.is_empty(), "should fail open: {input:?}");
        assert_eq!(outcome.output, input, "should stay unchanged: {input:?}");
        assert!(outcome.stash_writes.is_empty());
    }
}

#[test]
fn fails_open_on_leading_or_trailing_whitespace_filenames() {
    let cases = [
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n\tmodified:    leading.txt\n",
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n\tmodified:   trailing.txt \n",
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n\trenamed:     old.txt -> new.txt\n",
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n\trenamed:    old.txt ->  new.txt\n",
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n\trenamed:    old.txt  -> new.txt\n",
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n\tmodified:    unstaged_lead.txt\n",
        "On branch main\nUnmerged paths:\n  (use \"git add/rm <file>...\" as appropriate to mark resolution)\n\tboth modified:    lead_conf.txt\n",
        "On branch main\nUntracked files:\n  (use \"git add <file>...\" to include in what will be committed)\n\t untracked_lead.txt\n",
        "On branch main\nIgnored files:\n  (use \"git add -f <file>...\" to include in what will be committed)\n\tignored_trail.log \n",
    ];

    for input in cases {
        assert!(VcsStatusCompressor::detect(input), "{input:?}");
        let outcome = VcsStatusCompressor.compress(input);
        assert!(outcome.operations.is_empty(), "{input:?}");
        assert_eq!(outcome.output, input, "{input:?}");
    }
}

#[test]
fn supports_wt_status_and_remote_variants_across_git_configs_and_states() {
    let cases = [
        (
            "\
On branch main
Your branch and 'origin/main' refer to different commits.
  (use \"git status --ahead-behind\" for details)

nothing to commit, working tree clean
",
            "\
On branch main
Your branch and 'origin/main' refer to different commits.
nothing to commit, working tree clean
",
        ),
        (
            "\
On branch main
Your branch is ahead of 'origin/main' by 2 commits.
  (use \"git push\" to publish your local commits)

It took 2.15 seconds to compute the branch ahead/behind values.
You can use '--no-ahead-behind' to avoid this.

nothing to commit
",
            "\
On branch main
Your branch is ahead of 'origin/main' by 2 commits.
It took 2.15 seconds to compute the branch ahead/behind values.
You can use '--no-ahead-behind' to avoid this.
nothing to commit
",
        ),
        (
            "\
On branch main

No commits yet

nothing to commit
",
            "On branch main\nNo commits yet\nnothing to commit\n",
        ),
        (
            "\
On branch main

No changes
",
            "On branch main\nNo changes\n",
        ),
        (
            "\
On branch main
Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
\tmodified:   src/a.rs

It took 3.42 seconds to enumerate untracked files.
See 'git help status' for information on how to improve this.

no changes added to commit (use \"git add\" and/or \"git commit -a\")
",
            "\
On branch main
Unstaged:
M src/a.rs
It took 3.42 seconds to enumerate untracked files.
See 'git help status' for information on how to improve this.
",
        ),
        (
            "\
On branch main
Untracked files:
  (use \"git add <file>...\" to include in what will be committed)
\tnew.txt

It took 2.75 seconds to enumerate untracked files,
but the results were cached, and subsequent runs may be faster.
See 'git help status' for information on how to improve this.

nothing added to commit but untracked files present (use \"git add\" to track)
",
            "\
On branch main
Untracked:
new.txt
It took 2.75 seconds to enumerate untracked files,
but the results were cached, and subsequent runs may be faster.
See 'git help status' for information on how to improve this.
",
        ),
        (
            "\
interactive rebase in progress; onto 66aafbe
Last command done (1 command done):
   edit d34a616 # c2
Next command to do (1 remaining command):
   pick 20c904f # c3
  (use \"git rebase --edit-todo\" to view and edit)
You are currently splitting a commit while rebasing branch 'main' on '66aafbe'.
  (Once your working directory is clean, run \"git rebase --continue\")

Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
\tmodified:   a.txt

no changes added to commit (use \"git add\" and/or \"git commit -a\")
",
            "\
interactive rebase in progress; onto 66aafbe
Last command done (1 command done):
   edit d34a616 # c2
Next command to do (1 remaining command):
   pick 20c904f # c3
You are currently splitting a commit while rebasing branch 'main' on '66aafbe'.
Unstaged:
M a.txt
",
        ),
        (
            "\
interactive rebase in progress; onto 66aafbe
You are currently editing a commit during a rebase.
  (use \"git commit --amend\" to amend the current commit)

nothing to commit, working tree clean
",
            "interactive rebase in progress; onto 66aafbe\nYou are currently editing a commit during a rebase.\nnothing to commit, working tree clean\n",
        ),
        (
            "\
interactive rebase in progress; onto 66aafbe
You are currently splitting a commit during a rebase.
  (Once your working directory is clean, run \"git rebase --continue\")

Changes not staged for commit:
\tmodified:   a.txt
",
            "interactive rebase in progress; onto 66aafbe\nYou are currently splitting a commit during a rebase.\nUnstaged:\nM a.txt\n",
        ),
        (
            "\
rebase in progress; onto 66aafbe
You are currently rebasing.
  (fix conflicts and then run \"git rebase --continue\")

Unmerged paths:
\tboth modified:   a.txt
",
            "rebase in progress; onto 66aafbe\nYou are currently rebasing.\nUnmerged:\nboth modified: a.txt\n",
        ),
        (
            "\
On branch main
Cherry-pick currently in progress.
  (run \"git cherry-pick --continue\" to continue)

Unmerged paths:
\tboth modified:   a.txt
",
            "On branch main\nCherry-pick currently in progress.\nUnmerged:\nboth modified: a.txt\n",
        ),
        (
            "\
On branch main
Revert currently in progress.
  (run \"git revert --continue\" to continue)

Unmerged paths:
\tboth modified:   a.txt
",
            "On branch main\nRevert currently in progress.\nUnmerged:\nboth modified: a.txt\n",
        ),
        (
            "\
On branch main
You are in the middle of an am session.
The current patch is empty.
  (use \"git am --skip\" to skip this patch)

nothing to commit, working tree clean
",
            "On branch main\nYou are in the middle of an am session.\nThe current patch is empty.\nnothing to commit, working tree clean\n",
        ),
    ];

    for (input, expected) in cases {
        assert!(VcsStatusCompressor::detect(input), "{input:?}");
        let outcome = VcsStatusCompressor.compress(input);
        assert_eq!(
            outcome.operations,
            [VcsStatusOperation::Reduction],
            "{input:?}"
        );
        assert_eq!(outcome.output, expected, "{input:?}");
    }
}

#[test]
fn supports_intent_to_add_new_file_and_renamed_in_unstaged_section() {
    let input = "\
On branch main
Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
  (use \"git restore <file>...\" to discard changes in working directory)
\tnew file:   ita_new.txt
\trenamed:    ita_old.txt -> ita_new_dest.txt

no changes added to commit (use \"git add\" and/or \"git commit -a\")
";

    assert!(VcsStatusCompressor::detect(input));
    let outcome = VcsStatusCompressor.compress(input);
    assert_eq!(outcome.operations, [VcsStatusOperation::Reduction]);
    assert_eq!(
        outcome.output,
        "\
On branch main
Unstaged:
A ita_new.txt
R ita_old.txt -> ita_new_dest.txt
"
    );
}

#[test]
fn fails_open_on_literal_brace_group_paths_while_keeping_single_param_braces() {
    for ambiguous in [
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n\tmodified:   dir/{a,b,c}\n",
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n\tmodified:   dir/{{a},b}\n",
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n\tmodified:   dir/{a,b\n",
        "On branch main\nUntracked files:\n  (use \"git add <file>...\" to include in what will be committed)\n\tdir/{x,y}\n",
    ] {
        assert!(VcsStatusCompressor::detect(ambiguous), "{ambiguous:?}");
        let outcome = VcsStatusCompressor.compress(ambiguous);
        assert!(outcome.operations.is_empty(), "{ambiguous:?}");
        assert_eq!(outcome.output, ambiguous, "{ambiguous:?}");
    }

    let safe_braces = "\
On branch main
Changes not staged for commit:
  (use \"git add <file>...\" to update what will be committed)
\tmodified:   routes/{id}.tsx
\tmodified:   dir/{a}/x,y/{b}
\tmodified:   dir/{id
\tmodified:   app/users/[id]/layout.tsx
\tmodified:   app/users/[id]/loading.tsx
\tmodified:   app/users/[id]/page.tsx
\tmodified:   log/*.tmp
\tmodified:   log/?.tmp
\tmodified:   log/[ab].tmp
";
    let outcome = VcsStatusCompressor.compress(safe_braces);
    assert_eq!(outcome.operations, [VcsStatusOperation::Reduction]);
    assert_eq!(
        outcome.output,
        "\
On branch main
Unstaged:
M routes/{id}.tsx
M dir/{a}/x,y/{b}
M dir/{id
M app/users/[id]/{layout.tsx,loading.tsx,page.tsx}
M log/*.tmp
M log/?.tmp
M log/[ab].tmp
"
    );
}

#[test]
fn detect_rejects_compound_outputs_and_accepts_over_64k_pure_status() {
    let mut over_200_compound = String::from(
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n",
    );
    for i in 0..220 {
        over_200_compound.push_str(&format!("\tmodified:   src/file_{i:03}.rs\n"));
    }
    over_200_compound.push_str("\n   Compiling app v0.1.0\n    Finished `dev` profile in 0.42s\n");
    assert!(!VcsStatusCompressor::detect(&over_200_compound));

    // >64 KiB pure git status stays detectable (including trailing footer).
    let mut huge_status = String::from(
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n",
    );
    for i in 0..1600 {
        huge_status.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:04}.rs\n"
        ));
    }
    assert!(huge_status.len() > 64 * 1024);
    assert!(VcsStatusCompressor::detect(&huge_status));

    // >64 KiB status prefix followed by build output must NOT be claimed as VcsStatus.
    let huge_compound = format!(
        "{huge_status}\n   Compiling demo v0.1.0 (/work/demo)\nerror[E0308]: mismatched types\n  --> src/main.rs:12:5\n    Finished `dev` profile [unoptimized + debuginfo] target(s) in 0.42s\n"
    );
    assert!(!VcsStatusCompressor::detect(&huge_compound));

    // >64 KiB status prefix followed by `git status -v` diff must NOT be claimed as VcsStatus.
    let huge_verbose = format!(
        "{huge_status}\ndiff --git a/src/main.rs b/src/main.rs\n--- a/src/main.rs\n+++ b/src/main.rs\n@@ -1 +1 @@\n-old\n+new\n"
    );
    assert!(!VcsStatusCompressor::detect(&huge_verbose));

    // >64 KiB staged status followed by tab-indented build lines (without a
    // blank line) must fail grammar validation under the active Staged section.
    let mut huge_staged = String::from(
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n",
    );
    for i in 0..1700 {
        huge_staged.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:04}.rs\n"
        ));
    }
    let mut tab_tail_compound = huge_staged.clone();
    for i in 0..200 {
        tab_tail_compound.push_str(&format!(
            "\tCompiling dep_{i:04} v0.1.0 (/work/dep_{i:04})\n"
        ));
    }
    assert!(!VcsStatusCompressor::detect(&tab_tail_compound));

    // >64 KiB status + non-status middle + >64 KiB status tail must also fail.
    let sandwiched = format!(
        "{huge_staged}\n   Compiling demo v0.1.0 (/work/demo)\n    Finished `dev` profile in 0.42s\n\n{huge_staged}"
    );
    assert!(!VcsStatusCompressor::detect(&sandwiched));

    // Inputs above the bounded 1 MiB detection ceiling fail open cleanly.
    let mut over_1mib = String::from(
        "On branch main\nChanges not staged for commit:\n  (use \"git add <file>...\" to update what will be committed)\n",
    );
    for i in 0..17_000 {
        over_1mib.push_str(&format!(
            "\tmodified:   packages/service_alpha/src/components/module_{i:05}.rs\n"
        ));
    }
    assert!(over_1mib.len() > 1024 * 1024);
    assert!(!VcsStatusCompressor::detect(&over_1mib));

    // Empty section without truncation must still be rejected by detect.
    assert!(!VcsStatusCompressor::detect(
        "On branch main\nChanges to be committed:\n  (use \"git restore --staged <file>...\" to unstage)\n"
    ));
}

#[test]
fn fails_open_when_untracked_or_ignored_path_collides_with_compact_framing() {
    for path in [
        "Staged:",
        "Unmerged:",
        "Unstaged:",
        "Untracked:",
        "Ignored:",
        "Your stash currently has 1 entry",
        "nothing to commit, working tree clean",
        "No changes",
        "Untracked files not listed",
        "It took 2.15 seconds to enumerate untracked files.",
        "It took 2.15 seconds to enumerate untracked files,",
        "but the results were cached, and subsequent runs may be faster.",
        "See 'git help status' for information on how to improve this.",
    ] {
        let untracked = format!(
            "On branch main\nUntracked files:\n  (use \"git add <file>...\" to include in what will be committed)\n\t{path}\n\nnothing added to commit but untracked files present (use \"git add\" to track)\n"
        );
        assert!(VcsStatusCompressor::detect(&untracked), "{path}");
        let outcome = VcsStatusCompressor.compress(&untracked);
        assert!(outcome.operations.is_empty(), "{path}");
        assert_eq!(outcome.output, untracked, "{path}");

        let ignored = format!(
            "On branch main\nIgnored files:\n  (use \"git add -f <file>...\" to include in what will be committed)\n\t{path}\n\nnothing to commit, working tree clean\n"
        );
        assert!(VcsStatusCompressor::detect(&ignored), "ignored {path}");
        let ignored_outcome = VcsStatusCompressor.compress(&ignored);
        assert!(ignored_outcome.operations.is_empty(), "ignored {path}");
        assert_eq!(ignored_outcome.output, ignored, "ignored {path}");
    }
}
