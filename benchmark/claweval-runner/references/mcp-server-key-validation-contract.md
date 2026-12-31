# MCP Server Key Validation Contract

`ce_runner.mcp_names` derives the task-scoped MCP server keys used by tool
injection and offline replay. Keys must match openclaw Gateway's
`sanitizeServerName` output: at most 30 characters using only `[A-Za-z0-9_-]`.
The module also validates the inputs before hashing so malformed task IDs and
internal prefixes fail with clear errors instead of codec or slice accidents.

## Task-id validation

- Non-string task IDs raise `TypeError` with the existing message
  `task_id must be a string, got <type>`.
- Strings containing lone UTF-16 surrogate code points (`U+D800`..`U+DFFF`)
  raise `ValueError` naming lone surrogates before MD5 encoding.
- Valid surrogate pairs (Python scalar emoji) and other Unicode text are
  accepted; unsafe characters still go through the hash fallback.
- Existing unsafe IDs such as whitespace-padded, dotted, NUL-containing, or
  non-ASCII IDs continue to hash with the same MD5 digest as before.

## Prefix validation

- Prefixes must be non-empty strings using only `[A-Za-z0-9_-]`.
- Prefixes shorter than 30 characters are accepted.
- Prefixes of length 30 or more are rejected because no room remains for a
  readable or hashed task identifier.
- Invalid prefixes raise `ValueError`; public helpers continue to pass
  `ce-mock-` and `ce-sb-`.

## Key generation

- A safe short task ID keeps the readable `prefix + task_id` form when the
  result fits in 30 characters and the sanitized task ID is unchanged.
- Long or unsafe task IDs use `prefix + md5(task_id_utf8)[:remaining]`.
- `_task_id_digest` hashes UTF-8 bytes and truncates to the requested length.
- Keys never exceed 30 characters and contain only safe characters.

## Helpers

- `_has_lone_surrogate(text)` scans for surrogate code points.
- `_validate_task_id(value)` enforces string type and surrogate-free text.
- `_validate_prefix(value)` enforces non-empty safe prefixes under 30 chars.
- `_task_id_digest(task_id, length)` returns the MD5 hex prefix.

## Error behavior

- Surrogate errors use `ValueError` with a fixed message that never echoes
  the task ID.
- Prefix errors use `ValueError` and distinguish empty/non-string input, unsafe
  characters, and prefixes that leave no room.
- Type errors keep the historical `task_id must be a string` wording.
- Hashing uses UTF-8 encoding and never falls back to replacement characters.
- Readable keys are only produced when the sanitized ID equals the original
  ID and the combined key fits within 30 characters.

## Compatibility notes

- Public helpers `mock_mcp_name` and `sandbox_mcp_name` keep their signatures
  and readable prefixes.
- Existing gateway-safe key expectations for dotted, spaced, non-ASCII, empty,
  and control-containing task IDs are unchanged.
- The new validation runs before any hashing or slicing, so invalid inputs
  never reach the MD5 encoder with unencodable text.

## Scope

Only server-key derivation and its internal helpers are covered. Task
injection, allow/deny pattern assembly, and gateway behavior are unchanged.

This keeps existing callers compatible while rejecting malformed inputs early.

Validation is pure and deterministic for every input.
