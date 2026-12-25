# SWE Runner Patch Extraction

`extract_patch()` stages the workspace, runs `git diff --cached` with the patch policy pathspecs, and returns the cleaned `model_patch`.

`git add -A` cannot index an untracked nested git repository without a commit
(for example after `git init scratch`). `extract_patch()` lists untracked
entries with `git ls-files --others --exclude-standard -z` from the repository
root (`git rev-parse --show-toplevel`) and excludes non-bare nested
repositories (`.git` directory or file) whose `HEAD` is unborn with
`git add -A -- :/ :(top,exclude,literal)<path>`; otherwise it uses plain
`git add -A`. `stage_all()` stays a low-level helper.

Non-bare committed nested repositories are still staged as gitlinks and
removed by the policy. Bare nested repositories and committed nested
repositories inside tracked directories keep their pre-existing behavior
(contents staged as regular files). `:(top,exclude,literal)` requires git >= 1.9.
`.git` probe `OSError`s (for example `PermissionError`) are logged and treated as present so `git rev-parse` decides.
