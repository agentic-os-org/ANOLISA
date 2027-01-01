# Trace metadata sanitization contract

`TraceCollectionPlan.resolve()` sanitizes raw `run_metadata.json` strings before
the OpenClaw trace source resolves profile directories, session IDs, and
instance IDs. Redo metadata can retain a stale or malformed path for a case
whose new attempt only records a session ID; the resolver must not crash or
silently skip the run-local profile.

## Raw validation before trimming

Every metadata string is checked in its raw form before any trimming:

- Non-string values are ignored.
- Blank strings and whitespace-only strings are ignored.
- Strings containing non-printable characters are ignored, including NUL,
  newline, tab, DEL, and Unicode control characters. A path with a trailing
  newline is rejected as non-printable rather than trimmed into a valid path.
- Printable strings with ordinary surrounding spaces are trimmed and kept.

## Recorded profile directories

`openclaw_profile_dirs` is a mapping from case or instance ID to profile path.
Both keys and values pass the raw validation rules above:

- Invalid or blank entries are dropped.
- Valid entries are trimmed on both key and value.
- Duplicate keys produced by trimming keep the first cleaned entry.
- When at least one valid entry remains, the sanitized list is used for
  collection.

## Session and instance identifiers

`session_ids` and `instance_ids` follow the same raw validation and trimming
rules:

- Blank, non-string, or non-printable session keys, session values, and
  instance IDs are ignored.
- Printable identifiers with surrounding spaces are trimmed before matching
  session files and recording `issue_id` values.
- Duplicate cleaned instance IDs collapse to one entry.
- If two different cleaned instance IDs map to the same cleaned session ID,
  the existing multiple-instance error is raised.
