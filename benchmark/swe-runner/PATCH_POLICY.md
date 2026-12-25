# SWE Runner Patch Policy

`extract_patch()` in `src/swe_runner/run/workspace/patches.py` produces the
`model_patch` submitted to SWE-bench. Three tables in
`src/swe_runner/run/workspace/patch_policy.py` keep that patch applicable:

- `REPO_EXCLUDE_RULES` is appended to `.git/info/exclude` before the agent
  runs, so tooling side effects are not staged by the final `git add -A`.
- `_PATCH_DIFF_EXCLUDE_PATHSPECS` holds the root-anchored rules.
- `PATCH_DIFF_EXCLUDE_PATHSPECS` is passed to `git diff --cached`, so tests,
  docs, project/build configuration, build output, caches, and agent artifacts
  are dropped from the diff.

Every root-anchored pathspec is expanded with a `**/` variant so the same rule
applies at the repository root and in nested directories. That includes nested
project/build configuration (`setup.py`, `pyproject.toml`, `Makefile`,
`Dockerfile`, `package.json`, lockfiles, `requirements*.txt`) and nested
documentation (`docs/**`, `doc/**`, `*.md`, `*.rst`), matching the existing
root-level policy. The `.runner/`, `.local/`, and `*.pyo` rules are also
applied at any depth.
