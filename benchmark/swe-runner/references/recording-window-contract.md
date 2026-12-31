# OpenClaw trace recording window contract

`OpenClawJsonlTraceRecorder.record_window` and the convenience wrapper
`record_openclaw_jsonl_traces_in_window` accept an explicit nanosecond window.
Both entry points validate the same rules before resolving trace roots or
scanning profiles:

- `start_ns` and `end_ns` must be integers (booleans are rejected)
- both timestamps must be non-negative
- `end_ns` must be greater than or equal to `start_ns`

Invalid windows raise `ValueError` naming the offending field. Zero-width
windows such as `(0, 0)` remain valid. Window validation runs before trace root
path validation so callers see the timestamp error first, while valid windows
still reject invalid trace roots with the existing extraction error.

## Session bindings

`session_instances` maps a recorded OpenClaw session ID to the original task
instance ID. The mapping is validated before scanning transcripts:

- keys must be non-empty strings without Unicode control characters
- non-string or blank values are ignored, preserving fallback to the transcript
  `issue_id` (matching existing behavior for `""`, spaces, `None`, and numbers)
- string values must not contain control characters such as NUL, newlines,
  tabs, DEL, or C1 controls
- non-mapping values are rejected

`instance_ids` and `session_ids` selection sets are validated next: they must
be sets or frozensets of non-empty strings without control characters. Safe
bindings continue to override the transcript `issue_id` and choose the trace
directory. Unicode characters that are not control characters remain allowed.

## Ordering and error details

Validation order is stable: window timestamps are checked first, then session
bindings, then the trace root path. A reversed window paired with a malformed
binding therefore reports the window error, while a valid window and binding
still reach the existing trace root validation.

Error messages include the offending field and received value where practical,
such as `start_ns must be an integer nanosecond timestamp, got True` and
`end_ns must be non-negative, got -7`. Tests cover direct recorder calls and the
convenience wrapper so both entry points stay consistent.
