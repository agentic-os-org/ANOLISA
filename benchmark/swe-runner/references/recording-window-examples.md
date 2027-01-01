# OpenClaw trace recording window examples

| Input | Result |
|---|---|
| `start_ns=0, end_ns=10` | accepted |
| `start_ns=10, end_ns=10` | accepted |
| `start_ns=0, end_ns=0` | accepted |
| `start_ns=True, end_ns=10` | `ValueError`: start_ns must be an integer |
| `start_ns=0, end_ns=1.5` | `ValueError`: end_ns must be an integer |
| `start_ns=-1, end_ns=10` | `ValueError`: start_ns must be non-negative |
| `start_ns=5, end_ns=4` | `ValueError`: end_ns must be >= start_ns |

| Binding input | Result |
|---|---|
| `{"s1": "inst-1"}` | accepted; trace uses `inst-1` |
| `{"s1": "   "}` | ignored; transcript `issue_id` kept |
| `{"s1": None}` | ignored; transcript `issue_id` kept |
| `{"s1": 123}` | ignored; transcript `issue_id` kept |
| `{"s1": "bad\\x00id"}` | `ValueError`: control characters |
| `{"s\\n1": "inst-1"}` | `ValueError`: invalid session key |
| `["s1"]` | `ValueError`: session_instances must be a mapping |

## Validation order examples

| Inputs | Reported error |
|---|---|
| reversed window + invalid binding | `end_ns must be >= start_ns` |
| invalid binding + invalid trace root | `session_instances binding ... control characters` |
| valid window + invalid binding | binding control-character error |
| valid window + valid binding + invalid trace root | `Invalid trace_root` |

Unicode session IDs and instance IDs without control characters are accepted;
blank or non-string binding values are ignored so the transcript's own
`issue_id` remains in use.

| Selection set input | Result |
|---|---|
| `instance_ids={"inst-1"}` | accepted |
| `instance_ids=["inst-1"]` | `ValueError`: must be a set |
| `session_ids={"bad\x00id"}` | `ValueError`: control characters |
| `session_ids={""}` | `ValueError`: non-empty strings |
