# Runtime path home expansion contract

`ce_runner.runtime_paths` validates file paths for trace conversion and MCP
bridge entrypoints before they reach the filesystem or a subprocess. A leading
`~` is expanded only when the selected home directory is usable.

## Home sources

The helpers resolve the current user's home from the platform environment:

- POSIX: `HOME`, then the password database entry used by `Path.home()`.
- Windows: `USERPROFILE`, then `HOMEPATH` (combined with `HOMEDRIVE`), then
  `HOME`.

A usable home must be a nonblank string with no Unicode control characters and
an absolute path. Relative values such as `.`, `..`, `relative`, `relative/home`
or `C:relative` are rejected instead of being joined to the working directory.
On Windows a complete UNC share root such as `\\server\share\` is accepted,
while an incomplete UNC share with an empty server or share is rejected. A
named user prefix (`~someone/file`) is accepted only when the password
database reports an absolute home directory for that user.

## Expansion behavior

`normalize_runtime_file_path()` returns the validated path string without
trimming literal spaces:

- `~/trace.jsonl` expands against the usable home.
- `~` and `~/` remain directory targets and are rejected.
- `./~/trace.jsonl` is anchored to the current working directory as a literal
  `~` directory, not expanded as a home prefix.
- Plain relative paths such as `trace.jsonl` and `nested/out.json` stay
  relative to the caller's working directory.
- Blank values, NUL bytes and control characters are rejected with
  `ValueError`.

When the home source is blank, relative, contains control characters, or
cannot be resolved, expansion raises a `ValueError` mentioning the home
directory. The helpers never fall back to the working directory or another
environment variable.

## Validation helpers

`validate_runtime_file_path()` normalizes the path, checks existing ancestors,
and requires an existing regular file when `must_exist=True`. Directories,
broken links, FIFOs and other non-regular entries are rejected.

`validate_output_file_path()` applies the same rules with `must_exist=False`,
resolves an existing output symlink, rejects non-regular targets, and refuses
to overwrite any input path. With a relative home, validation fails before any
alias check or directory lookup can touch the working directory.

## CLI behavior

The trace converter preflight catches these validation errors and exits with
status 2, reporting the offending option name (`--session`, `--output`,
`--audit-data`) and the home-directory error. Conversion does not start when a
home cannot be resolved.

## Compatibility

Absolute homes continue to expand exactly as before, including homes whose
path contains literal spaces. Explicit relative paths without `~` are
unchanged. Jobs that previously relied on a relative home must set an absolute
home or pass explicit relative paths.
