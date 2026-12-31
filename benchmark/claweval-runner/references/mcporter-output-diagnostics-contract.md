# MCPorter output diagnostic contract

MCPorter runs Node, and with stderr merged into stdout Node may write warning
diagnostics before or after the tool payload. The decoder must remove only
complete diagnostic lines at the edges so the JSON payload or raw receipt in
the middle remains intact.

## Recognized edge diagnostics

The edge trimmer recognizes these Node warning forms:

- `(node:<pid>) Warning: <message>` for warnings emitted without a custom
  warning type;
- `(node:<pid>) <Type>Warning: <message>`, such as `ExperimentalWarning`;
- `(node:<pid>) [DEP<number>] <Type>Warning: <message>` for deprecation
  warnings;
- `(Use \`node --trace-warnings ...\` to show where the warning was created)`;
- blank lines at either edge.

Lines that merely contain the word `Warning` without the `(node:<pid>)`
prefix are ordinary output and must not be trimmed. Warning text in the middle
of the payload is also left untouched, so two receipts cannot be joined or
mistaken for one.

## Parsing behavior

`output_lines` normalizes CRLF and bare CR line endings, returns the full
normalized line list, and reports the half-open range `[start, end)` left
after edge diagnostics are removed. Callers join that range with newlines
before parsing JSON or a raw receipt.

`bridge_error_status` uses the trimmed range when checking both a single
`{"clawEvalStatus": <status>}` JSON receipt and a Node-inspected raw object.
`unwrap_raw_mcporter` also trims edge diagnostics before reading the raw text
field, so a warning line cannot hide a successful raw result.

## Failure boundaries

A malformed receipt, a value with the wrong JSON type, multiple receipts, or
unrelated trailing text must keep returning no bridge status. Trimming only
complete lines preserves that boundary: a warning that appears inside a JSON
string is payload data, not a diagnostic line.

## Scope and ordering

The trimmer operates on line boundaries only. It does not attempt to strip
diagnostics that appear between two JSON fragments or in the middle of a
single line. If a warning is emitted after a complete JSON receipt, the
receipt remains the only line in the returned range.

Diagnostics are matched after leading and trailing whitespace is removed from
each line. The original line text is preserved in the returned list so callers
can report or log the raw output when parsing fails.

## Compatibility notes

- Blank lines at both edges are ignored along with diagnostic lines.
- A blank line between a warning and the payload is removed when it is at the
  edge; blank lines inside the payload are preserved.
- A bare carriage return is normalized to a newline before matching.
- Warning text without the Node process prefix stays in the payload.
- Multiple warning lines at the same edge are all removed.

## Caller expectations

Callers that parse JSON should use the joined trimmed range rather than the
raw body. Callers that inspect raw Node output should let the raw unwrapper
trim the body or pass an already trimmed payload; both paths produce the same
text result. When no bridge status is present, the status lookup returns
`None` rather than a generic server error.

## Test coverage

The companion tests exercise plain warnings, typed warnings, deprecation
warnings, trace warning hints, CRLF input, warning lines at both edges, and
non-warning lines that contain the word Warning. They also verify that raw
success and failure receipts survive edge diagnostics.
