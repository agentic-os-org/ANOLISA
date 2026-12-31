# Windows Path Component Examples

## Device names with padding and extensions

These final components are rejected even when the host is POSIX:

- `CON `
- `CON .txt`
- `NUL .log`
- `AUX  `
- `COM1 .txt`
- `COM9. `
- `LPT1 .log`
- `LPT9. `
- `dir/CON `
- `dir/nul .json`

## Stream suffixes

A colon after the first character introduces an alternate data stream or
invalid Windows path component. These are rejected:

- `CON:stream`
- `nul:$DATA`
- `notes:stream`
- `dir/file:stream`
- `C:/work/file:stream`

Drive-prefixed plain names such as `C:secret`, `c:notes.txt`, and
`C:/work/nul1.json` are accepted when their final component is not reserved.

## Characters rejected in a component

- NUL, newline, carriage return, tab, ESC, and DEL control bytes.
- `<`, `>`, `"`, `|`, `?`, and `*`.

## Names preserved

- `nul1.json`, `console.log`, `com10.txt`, `aux-1.log`, `COM0.txt`.
- `trace. ` and ` spaced.jsonl ` with literal trailing spaces.
- `C:/work/ spaced dir /trace.jsonl` with spaces in directory names.
- On POSIX hosts, literal backslash filenames such as `notes\CON.log` and
  `C:\work\nul.json` remain accepted because backslash is not a separator
  there; Windows hosts resolve their final component through
  `PureWindowsPath` and apply the same device rules.

## Validation API

`validate_windows_path_component(raw, label="output")` returns `None` for safe
components and raises `ValueError` for unsafe ones. The diagnostic includes
the label and the rejected value, for example:

`output must not name a Windows reserved device or end with a trailing dot: CON `
