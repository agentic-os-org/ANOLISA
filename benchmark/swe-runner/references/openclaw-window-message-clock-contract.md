# OpenClaw Window Message Clock Contract

`swe_runner.trace_extraction.openclaw_jsonl` dates OpenClaw JSONL sessions
through `_timestamp_ns`. Wrapped OpenClaw records can carry their only clock in
`message.timestamp`, so time-window selection must use it as a fallback.

## Envelope precedence

Envelope fields keep their existing order and parsing rules:

`timestamp_ns`, `timestampNs`, `created_at_ns`, `createdAtNs`, `timestamp`,
`created_at`, `createdAt`, `time`.

A valid envelope field always wins over `message.timestamp`. An invalid or
missing envelope field keeps the existing warning/fallback path, then the
nested message clock is considered only after every envelope field is unusable.
When a valid envelope field exists, a malformed nested clock is not parsed or
reported.

## Native message clock

`message.timestamp` follows the Pi/ClawEval convention:

- A non-negative integer or finite float is milliseconds.
- A numeric string containing only ASCII digits is also milliseconds.
- An ISO-8601 string is parsed with its fractional nanoseconds preserved.
- Negative, boolean, non-finite, malformed, or out-of-range values leave the
  entry undated. Malformed values log a warning naming `message.timestamp`.

## Window and selection behavior

When a step receives a message clock, `steps[].timestamp_ns`, optional
`steps[].timestamp`, `first_event_at`, and `last_event_at` use that instant.
Window bounds are inclusive and apply to the first dated step as before.

Truly undated transcripts keep their existing inclusion behavior, and an
explicit `session_ids` selection continues to bypass the time window. Session
header bounds, token usage, linked-branch selection, and `summary_only` output
keep their existing contracts.
