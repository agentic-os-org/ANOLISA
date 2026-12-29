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

## Trace text token boundary

Trace metrics count textual response values with the `cl100k_base` encoding.
The counting helper accepts `str` and UTF-8 byte-oriented values. Invalid byte
sequences are decoded with replacement so a damaged SQLite text cell does not
abort the report. A leading UTF-8 BOM inside a value remains payload text.

Numbers, booleans, mappings, sequences, and other metadata values contribute
zero tokens. They are not converted to strings because usage counters and
structured records are not transcript text. Empty text also contributes zero
and does not initialize the lazy tokenizer.

Literal model markers such as `<|endoftext|>` are encoded as ordinary text.
Lone UTF-16 surrogates are replaced while valid surrogate pairs are preserved.
This keeps malformed text rows measurable without weakening the special-token
policy or changing the stored event payload.

The boundary is shared by JSONL reconstruction and direct trace metric calls.
Callers should pass the original text or bytes value and let the helper apply
the same decoding policy for every source.
