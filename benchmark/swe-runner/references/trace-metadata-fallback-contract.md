# Trace metadata fallback and explicit profile roots

When all recorded profile directories are invalid and the run-local
`openclaw-profiles` directory next to `run_metadata.json` exists, the invalid
entries are dropped so source resolution falls back to that run-local root and
collects the new attempt's trace. When no run-local fallback exists, the
previous validation error for invalid recorded profile directories is
preserved so a missing fallback is not mistaken for an empty run.

## Explicit profiles directory

`openclaw_profiles_dir` accepts either a string or a path object in the
resolver API. The path is validated as a directory target before collection,
and an explicit value overrides recorded profile directories. Blank or
non-printable raw explicit paths are rejected with `ExtractionError`; literal
paths with spaces keep their existing meaning.

## Compatibility

Valid metadata without blank, control, or padded strings resolves exactly as
before. The trace plan fields, report schema, and collection output format are
unchanged. Recorded profile directory mappings that remain valid keep their
order after deduplication, and session binding errors keep their existing
messages.

## Regression coverage

`tests/unit/trace_extraction/test_openclaw_metadata_sanitization.py` covers
whitespace, newline, NUL, tab, and control-character profile directories,
fallback behavior, trimmed session and instance identifiers, mixed valid and
invalid entries, and explicit string or path profile directories.

`tests/unit/trace_extraction/test_trace_metadata_path_validation.py` covers
raw validation before trimming, leading and trailing control characters,
trimmed identifiers in collected traces, duplicate session bindings, blank
keys, fallback with multiple cases, and rejected explicit paths.
