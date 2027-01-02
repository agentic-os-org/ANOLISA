# OpenClaw Window Message Clock Examples

## Wrapped session window

Three sessions `run-1`, `run0`, and `run1` contain only assistant messages with
`message.timestamp` values `1700000000000 - 1`, `1700000000000`, and
`1700000000000 + 1`. For the inclusive window
`start_ns = end_ns = 1700000000000000000`:

- Only `run0` is selected.
- `run0` has one step with `timestamp_ns = 1700000000000000000`.
- `first_event_at` and `last_event_at` are `2023-11-14T22:13:20+00:00`.
- Totals are 10 input and 2 output tokens, not 30 and 6.

Windows covering only `run-1` or only `run1` select that single session.
Windows before or after all three select none.

## Clock precedence examples

| Entry | Result |
|---|---|
| `{"timestamp": "2023-11-14T22:13:20Z", "message": {"timestamp": 123}}` | Envelope instant |
| `{"timestamp_ns": 0, "message": {"timestamp": 1700000000000}}` | `0` |
| `{"created_at": "...", "message": {"timestamp": 123}}` | Envelope instant |
| `{"timestamp": "invalid", "message": {"timestamp": 1700000000000}}` | `1700000000000000000` |
| `{"message": {"timestamp": 123}}` | `123000000` |
| `{"message": {"timestamp": "123"}}` | `123000000` |
| `{"message": {"timestamp": "2024-01-01T00:00:00.123456789Z"}}` | `1704067200123456789` |
| `{"message": {"timestamp": 1700000000000.5}}` | `1700000000000500000` |
| `{"message": {"timestamp": -1}}` or `true` or `"invalid"` | Undated / warning |

## Selection examples

- An undated sibling remains included by a time window, while dated message
  clock siblings outside the window are excluded.
- `session_ids={"run-1"}` still selects `run-1` outside the window and keeps its
  message clock on the step.
- `summary_only=True` applies the same message clock window filter.
