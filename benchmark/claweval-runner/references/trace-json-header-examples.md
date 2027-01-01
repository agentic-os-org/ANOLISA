# Trace JSON header examples

| First record | `read_trace_header` result |
|---|---|
| `{"type":"trace_start","trace_id":"trial-7"}` | `("trial-7", True)` |
| BOM + valid trace start | `("trial-7", True)` |
| blank lines then valid trace start | `("trial-7", True)` |
| `{"type":"trace_start"}` | `(None, False)` |
| `{"type":"trace_start","trace_id":123}` | `(None, False)` |
| `{"type":"trace_start","trace_id":"   "}` | `(None, False)` |
| `{"type":"trace_start","trace_id":"bad\\x00id"}` | `(None, False)` |
| `{"type":"trace_start","trace_id":"one","trace_id":"two"}` | `(None, False)` |
| `{"type":"trace_end","trace_id":"trial-7"}` | `(None, False)` |
| malformed JSON / array / invalid UTF-8 | `(None, False)` |

`parse_trace_event` returns `None` for duplicate fields at any depth, non-finite
constants, non-object roots, invalid UTF-8, and deeply nested input. Regular
events such as `{"type":"trace_end","input_tokens":5}` remain accepted.

## Duplicate and malformed inputs

| Input | Result |
|---|---|
| `{"type":"trace_start","trace_id":"one","trace_id":"two"}` | `(None, False)` |
| `{"type":"trace_start","type":"trace_end","trace_id":"t1"}` | `(None, False)` |
| `{"type":"trace_start","trace_id":"t1","a":1,"\u0061":2}` | `(None, False)` |
| `{"type":"trace_start","trace_id":"bad\nid"}` | `(None, False)` |
| `{"type":"trace_start","trace_id":"trial_\u4e2d\u6587"}` | `("trial_\u4e2d\u6587", True)` |
| `true` / `null` / `42` | `(None, False)` |
| trailing garbage after JSON | `(None, False)` |

Repeated keys are rejected even when one spelling uses a JSON Unicode escape,
because the decoder compares decoded field names before the event is returned.
