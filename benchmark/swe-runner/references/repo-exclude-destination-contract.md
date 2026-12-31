# Repository Exclude Destination Contract

`install_repo_exclude_rules` appends runner patch-exclusion patterns into a
checkout's `.git/info/exclude` file. The file is host repository metadata, so
the installer must validate every destination component before creating a
directory or writing bytes. A malformed checkout must fail with `ValueError`
or be skipped without touching files outside the checkout.

## Checkout classification

The `.git` entry is inspected with `lstat` rather than followed:

- Missing `.git` means the directory is not a checkout and is skipped.
- A regular `.git` file is a linked worktree or submodule pointer and is
  skipped unchanged.
- A `.git` directory is a normal checkout and may receive exclude rules.
- A `.git` symlink is rejected because writes would escape the repository.
- Other entry types are skipped like non-repositories.

## Info directory

`.git/info` may be missing, in which case it is created later. When present it
must be a real directory: a symlink or a non-directory entry is rejected with
a `ValueError` naming the info path. The resolved directory still passes the
shared directory-path validation before use.

## Exclude file

The existing `info/exclude` entry is inspected with `lstat`:

- Missing entry is allowed and a new regular file will be created.
- Symbolic links are rejected; the message preserves the existing symlink
  diagnostic.
- Directories, FIFOs, sockets, devices, and other non-regular entries are
  rejected as non-regular files instead of blocking or failing during read.
- Hard links (`st_nlink != 1`) are rejected so truncating and rewriting the
exclude file cannot mutate another path's content.
- A regular file with a single link keeps the existing byte-preserving,
  idempotent append behavior, including non-UTF-8 content and CRLF/NUL rules.

## Error behavior

Inspection failures are wrapped as `ValueError` naming the path component.
The installer never creates `.git/info`, temporary files, or rewritten
exclude content before destination validation succeeds.

## Existing append rules

Once the destination is validated, rule matching keeps the existing Git line
handling contract:

- Existing bytes are preserved verbatim; files are read and written as bytes
  rather than round-tripped through UTF-8.
- A UTF-8 BOM at the start of the file is ignored when comparing rule lines.
- A NUL byte terminates a rule line for comparison purposes.
- CRLF line endings are recognized, and unescaped trailing spaces are trimmed
  when comparing existing rules.
- Missing rules are appended with a newline boundary and a trailing newline.
- A second invocation with the same rules writes nothing.

## Helper functions

- `_lstat_or_none(path)` returns an `lstat` result, `None` for a missing path,
  and raises `ValueError` for other `OSError` failures.
- `_git_directory(repo_dir, instance_id=...)` classifies `.git` as directory,
  skipped pointer, or rejected symlink.
- `_git_info_directory(git_dir)` accepts a missing or regular info directory
  and rejects symlinks or non-directories.
- `_existing_exclude_entry(exclude_path)` accepts a missing or regular
  single-link file and rejects symlinks, non-regular entries, and hard links.
