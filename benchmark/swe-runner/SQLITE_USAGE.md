# SQLite usage event decoding

`swe-runner token-report` reads per-turn and aggregate token events from
`openclaw-agent.sqlite`. Each stored `event_json` row is decoded independently.

## Error contract

Malformed event rows are skipped so one unusable row does not abort the whole
usage report. This includes invalid JSON, non-object roots, and JSON nested
deeply enough that Python's decoder raises `RecursionError`. Valid rows keep
their existing billing and aggregate-corroboration behavior.

## Python versions

Python 3.12 raises `RecursionError` while decoding deeply nested JSON. Newer
versions may parse the same document successfully; that path still validates
the decoded object and continues normally. Tests cover both the explicit
`RecursionError` path and the version-dependent deep document.
