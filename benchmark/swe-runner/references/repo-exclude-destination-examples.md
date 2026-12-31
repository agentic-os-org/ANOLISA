# Repository Exclude Destination Examples

## Accepted checkouts

- A normal checkout with `.git/` directory and missing `info/` receives the
  rules after `info/` is created.
- A normal checkout with a regular `info/exclude` preserves existing bytes and
  appends only missing rules; a second call is a no-op.
- A linked worktree whose `.git` is a regular file containing
  `gitdir: /repo/.git/worktrees/wt` is skipped and the file stays unchanged.
- A plain directory without `.git` is skipped with no files created.

## Rejected destinations

- `.git` symlink pointing to another directory: raises `ValueError` and the
  target's `info/exclude` is not created or modified.
- `.git/info` symlink pointing to another directory: raises `ValueError` and
  the target directory remains empty.
- `.git/info` that is a regular file: raises `ValueError` saying the info path
  must be a directory.
- `info/exclude` symlink: raises `ValueError` and the symlink target keeps its
  previous content.
- `info/exclude` directory: raises `ValueError` saying the exclude file must
  be a regular file.
- `info/exclude` FIFO: raises `ValueError` instead of blocking on read.
- `info/exclude` hard link to another path: raises `ValueError` and the other
  path keeps its content.

## Diagnostic examples

- `repo .git directory must not be a symlink: '/tmp/repo/.git'`
- `git info directory must not be a symlink: '/tmp/repo/.git/info'`
- `git exclude file must not be a symlink: '/tmp/repo/.git/info/exclude'`
- `git exclude file must be a regular file: '/tmp/repo/.git/info/exclude'`
- `git exclude file must not be a hard link to another file: ...`
- `Cannot inspect path component: ...` when `lstat` raises `OSError`.

## Existing behavior preserved

- Non-UTF-8 existing content (`# caf\xe9 user rule`) remains byte-identical at
  the start of the file after rules are appended.
- An existing rule with CRLF, a trailing space, or a NUL suffix is recognized
  as already present and not appended again.
- An escaped trailing space (`*.pyo\ `) is not treated as the plain rule.
- A bare CR does not split rule lines, and a BOM prefix is ignored while
  matching the first rule.
- Regular files with one link remain accepted even when empty or missing a
  trailing newline.

These rules keep `.git/info/exclude` updates idempotent across reruns while
preventing writes through links or special files.
