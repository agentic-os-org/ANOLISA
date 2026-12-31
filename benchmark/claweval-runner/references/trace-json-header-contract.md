# Trace JSON header contract

ClawEval trace files are JSONL streams whose first record identifies the trace.
`read_trace_header` binds the trace identity before a grading subprocess starts,
and `_read_grading_scores` later parses the same file with duplicate-key
detection. Both readers must agree on what a valid header is.

## Duplicate fields

`parse_trace_event` rejects repeated object keys at any nesting depth instead of
keeping the last value. A repeated `type`, `trace_id`, score, or nested field
makes the line ambiguous and returns `None`. Escaped spellings of the same key
are compared after decoding, so `a` and `\u0061` also collide. This matches the
grader's duplicate-key handling and prevents the header reader from binding one
`trace_id` while the grader rejects the file as ambiguous.

## Trace identity

`read_trace_header` returns `(trace_id, True)` only when the first non-blank
record is an object whose `type` is exactly `"trace_start"` and whose `trace_id`
is a non-empty string without Unicode control characters. The original string
is returned unchanged, including intentional padding and non-ASCII text.

The pair `(None, False)` is returned for:

- empty files, blank lines only, or a BOM-only line
- malformed JSON, invalid UTF-8, non-finite constants, or decoder recursion errors
- non-object roots or repeated fields
- a first record whose type is not `"trace_start"`
- missing, blank, non-string, or control-character `trace_id` values

A leading UTF-8 BOM is stripped once; a second BOM is treated as malformed
content rather than silently discarded.

## Compatibility

Valid events without duplicate fields, BOM handling, non-finite constant
rejection, and regular event payload parsing are unchanged.

## Why header and grader must agree

The grader opens the trace independently after the subprocess exits. If the
header reader accepts a repeated field by taking the last value, a file with two
different `trace_id` values could bind the header to one trial while the grader
rejects the file as ambiguous. Rejecting duplicate keys in both paths keeps the
trace identity single-valued and prevents usage or grading results from being
attributed to the wrong trial.

Trace IDs are compared verbatim. The header reader does not trim padding,
normalize Unicode, or rewrite escapes; it only rejects empty strings and
control characters that cannot be represented safely in logs and reports.
