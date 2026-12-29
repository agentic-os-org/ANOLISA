# Trace token-counting contract

This reference defines the input boundary for
`swe_runner.trace_extraction.token_counting.count_tokens`.

## Accepted values

| Input | Behavior |
| --- | --- |
| `str` | Encode as transcript text. |
| `bytes` | Decode as UTF-8 with replacement, then encode. |
| `bytearray` | Convert to bytes, decode as UTF-8 with replacement, then encode. |
| `memoryview` | Convert and decode like `bytearray`; an unusable view is skipped. |
| Any other value | Return zero without calling the tokenizer. |

The function returns a non-negative Python `int`. `None`, booleans, negative
numbers, non-finite floats, huge integers, mappings, and nested sequences are
metadata values rather than text. They are ignored instead of being rendered
with `str()`, which prevents malformed usage records from becoming transcript
tokens.

## Unicode and special markers

Invalid UTF-8 bytes become U+FFFD. A leading BOM supplied as value content is
preserved. Valid surrogate pairs are repaired to their scalar Unicode value,
and lone surrogates become U+FFFD. The encoder receives
`disallowed_special=()` so literal special-token markers count as ordinary
characters.

Empty strings and empty byte buffers return zero before lazy encoder loading.
The helper does not mutate the input object and does not rewrite stored trace
records. Aggregators may safely sum its result with other non-negative counts.

## Failure boundary

Input-shape errors are data quality issues and degrade to zero. Tokenizer
initialization failures remain visible to the caller because they indicate a
missing runtime dependency or an unavailable encoding resource.
