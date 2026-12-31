# Windows Path Component Validation Contract

`ce_runner.path_safety.validate_windows_path_component` checks the final
component of a path before ClawEval uses it for configuration, reports, worker
paths, or runtime artifacts. The check is portable: it runs on POSIX hosts too
so paths produced on one platform cannot silently retarget files on Windows.

## Reserved device names

Windows resolves the following stems as devices regardless of extension:
`CON`, `PRN`, `AUX`, `NUL`, `COM1` through `COM9`, and `LPT1` through `LPT9`.
Comparison is case-insensitive. The stem is the part before the first dot,
with trailing spaces and dots removed before comparison, because Windows
ignores that padding while resolving names.

Examples rejected as devices:

- `CON`, `nul.json`, `Aux.txt`, `COM1`, `com9.log`, `LPT9`, `lpt1.txt`.
- `CON `, `CON .txt`, `NUL .log`, `COM1 .log`, `LPT9. `.
- `C:CON`, `c:nul.txt`, `D:aux .log` after a drive prefix.

Names that merely start with a device prefix are preserved: `nul1.json`,
`console.log`, `com10.txt`, `aux-1.log`, and `COM0.txt` are not devices.

## Trailing dots and padding

A final component ending in a dot is rejected. Existing literal-space names
are preserved, including `trace. `, ` spaced.jsonl `, and directory names
containing spaces, because those bytes are meaningful on POSIX and in report
path handling.

## Stream separators and characters

A colon in the final component is treated as an alternate-data-stream
separator and rejected unless the component begins with a drive prefix such
as `C:`. Control characters (C0 and DEL) and the Windows-invalid characters
`<`, `>`, `"`, `|`, `?`, and `*` are rejected anywhere in the component.
Empty, `.`, and `..` components are not classified as reserved devices;
callers that require a file path reject directory syntax separately.

## Error contract

The validator raises `ValueError` naming the supplied label and the rejected
value. The message keeps the existing phrases "Windows reserved device" and
"trailing dot" so report and worker path callers retain their diagnostics.
