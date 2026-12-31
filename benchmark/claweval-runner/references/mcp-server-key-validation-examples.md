# MCP Server Key Validation Examples

## Rejected task IDs

- `mock_mcp_name("bad\ud800")` and `sandbox_mcp_name("bad\ud800")` raise
  `ValueError` mentioning lone surrogates.
- Lone low surrogates, reversed pairs, and surrogates anywhere in a longer ID
  are rejected the same way.
- Non-strings such as `None`, `123`, `b"T001"`, or `["T001"]` raise the
  existing `TypeError`.

## Task IDs that still hash

These IDs are not safe for readable keys and keep their existing MD5-based
keys:

- `T001.a`, `T001 demo`, `M084_v2.1-alpha`
- `\u4efb\u52a1001`
- empty string and whitespace-padded IDs such as ` T001 `
- IDs containing NUL, newline, tab, ESC, DEL, or C1 controls
- emoji-containing IDs such as `T001\U0001f680`

## Readable IDs

- `T001` -> `ce-mock-T001`, `ce-sb-T001`
- `T002_demo` -> `ce-mock-T002_demo`, `ce-sb-T002_demo`
- `M084_v2-1-alpha` -> `ce-mock-M084_v2-1-alpha`
- Boundary lengths: 22 characters for `ce-mock-`, 24 characters for
  `ce-sb-` remain readable; one extra character falls back to a 30-character
  hash key.

## Prefix examples

Accepted: `a`, `A`, `0`, `_`, `-`, `ce-mock-`, `ce-sb-`, `p1_2-`, and any
safe prefix up to 29 characters.

Rejected: empty string, non-strings, spaces, dots, slashes, `@`, NUL, newline,
non-ASCII characters, and prefixes of length 30 or more.

## Direct helper examples

- `_validate_task_id("T001")` returns `"T001"`.
- `_validate_task_id("bad\udfff")` raises `ValueError`.
- `_validate_prefix("ce-mock-")` returns `"ce-mock-"`.
- `_task_id_digest("M084_v2.1-alpha", 22)` returns the first 22 hex characters
  of the MD5 digest of its UTF-8 bytes.
- `_mcp_server_key("ce-mock-", "T001")` returns `"ce-mock-T001"`.

## Boundary and Unicode IDs

- `T` followed by `U+D800`, `U+D801`, `U+DBFF`, `U+DC00`, `U+DC01`, or
  `U+DFFF` raises a lone-surrogate `ValueError`.
- `T\U00010000` and `T\U0010ffff` are valid scalar text and hash with UTF-8
  MD5 bytes.
- `\u4efb\u52a1001`, `caf\u00e9`, and `\u00fcml\u00e4ut` hash deterministically
  using UTF-8 bytes.

## Error message expectations

- `task_id must be a string, got int` for non-string task IDs.
- `task_id must not contain lone surrogate code points` for lone surrogates.
- `server key prefix must be a non-empty string` for empty or non-string
  prefixes.
- `server key prefix must leave room for a task identifier` for prefixes of
  length 30 or more.
- `server key prefix must use only [A-Za-z0-9_-] characters` for unsafe
  prefix characters.

## Digest helper lengths

- `_task_id_digest("T001.a", 0)` returns `""`.
- `_task_id_digest("T001.a", 32)` returns the full MD5 hex digest.
- `_mcp_server_key("ce-mock-", "T001.a")` returns a 30-character key whose
  suffix is the first 22 hex characters of the task ID's MD5 digest.

## Existing behavior preserved

- Safe IDs keep readable keys when the total length is at most 30.
- Long or unsafe IDs hash deterministically and remain gateway-safe.
- Different prefixes produce different keys for the same task ID.
- Non-string task IDs raise the same TypeError as before.
