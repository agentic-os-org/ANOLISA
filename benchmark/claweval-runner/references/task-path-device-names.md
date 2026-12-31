# Task path Windows-safe names contract

`scripts/task_paths.py` validates task and trial report path arguments before
any file or directory operation. `expand_script_path()`,
`validate_file_target()`, and `validate_dir_target()` reject a final path
component that Windows would silently retarget or rewrite:

- Reserved device names `CON`, `PRN`, `AUX`, `NUL`, `COM1`-`COM9` and
  `LPT1`-`LPT9`, matched case-insensitively on the first dot-separated
  component (so `nul.json`, `aux.txt`, and `CON` are rejected).
- A final component ending with a dot, such as `trace.`.

The check applies to raw paths, tilde-expanded paths, and direct target
validators, including paths whose expanded home basename is reserved or ends
with a dot. Names that merely resemble a device (`nul1.json`, `console.log`,
`com10.txt`, `aux-1.log`) and literal spaces remain valid, matching the
existing space-preserving contract.

## Compatibility

No CLI option names or syntax change. Control characters, blank paths,
directory-only syntax, broken symlinks, and ancestor checks keep their
existing behavior. Callers that previously wrote task or report artifacts to a
Windows device name or a dot-terminated final component must choose a safe
name.

## Regression coverage

`tests/test_task_path_device_names.py` covers rejected device names and
trailing dots for all three helpers, tilde expansion, the Windows HOME-only
fallback, and safe lookalike names with literal spaces.
