# Capture evidence JSON limits

`validate_results.py` compares load-generator request IDs with AgentSight's
captured evidence. Most of that evidence carries an embedded JSON document:

- `genai_events.event_json` in the SQLite capture database,
- `J` lines of the FFI callback receipt stream (`ffi-events.log`),
- the event metadata decoded by `capture_status()` and the row classifier
  `capture_status_from_event()`.

Those documents are user-shaped data. A request body can be arbitrarily nested,
so a record's payload may fail to decode for reasons that have nothing to do with
the run being measured: truncated writes, invalid syntax, a non-text column, or
a document nested past Python's JSON decoder recursion limit.

## Behavior

`_decode_json()` treats every such failure the same way: the document is absent
metadata. The surrounding record keeps whatever the authoritative columns say.

| Reader | Undecodable metadata | Result |
| --- | --- | --- |
| `capture_status(status, event_json)` | derives the status from the row alone | No abandonment tag is invented, and `incomplete`/`interrupted` rows keep their existing normalized tags. |
| `load_captured(event_json)` | `event_json` contributes no request IDs | `call_id` / `trace_id` and `total_tokens` are still recorded. |
| `load_captured_incremental(event_json)` | same as the full read | Remaining rows in the same poll keep validating. |
| FFI `J` receipt | request ID still comes from the raw `[agentsight-benchmark:…]` marker | Recorded as `error` evidence with no token total instead of aborting the poll; later receipts are still read. |

A JSON object's `token_usage` and `metadata.status_code` are also read
defensively: a non-object `token_usage` contributes no token total, and a
`status_code` that is not an integer reads as `0` (unproven completion).

`find_request_ids()` walks nested dicts, lists and JSON-encoded strings with an
explicit stack instead of Python recursion, so deeply nested semantic events are
scanned without consuming the interpreter stack. It still decodes the nested
`request.raw_body` layer exactly as before; a value that cannot be decoded is
skipped.

## Out of scope

The JSONL log readers (`json_lines()` used for k6 output and request logs) do
their own per-record isolation and are tracked separately in issue #12782.
