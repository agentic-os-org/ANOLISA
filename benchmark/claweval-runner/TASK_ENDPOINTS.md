# Task tool endpoints

`task.yaml` may declare `tool_endpoints` mapping mock tool names to HTTP
endpoints. `src/ce_runner/task_endpoints.py` validates them before the mock
service manager, trace converter, tool injector, or batch preflight use them.

## Schema
- `tool_endpoints` must be a list when present; `null` or missing means none.
- Each entry must be a mapping with a non-empty string `tool_name`.
- `url` and `method` are optional strings; the manager uppercases `method`.

Malformed values raise `ValueError` naming the task source and entry index
instead of later `TypeError`/`AttributeError` failures.

## Consumers
- `mcp_mock_services.MockServiceManager` builds its tool-to-endpoint map from
  the validated entries.
- `session_trace_converter.convert_session_to_trace` validates
  `tool_endpoints`, `tools`, and `services` before indexing them.
- `tool_injector._collect_shifted_mock_ports` rejects malformed endpoints
  before configure/parallel setup touches OpenClaw config.
- `batch_runner._collect_task_inputs` validates endpoints during discovery.
- `scripts/debug_task.py` and `scripts/prompt_task.py` validate endpoints right
  after loading `task.yaml`, before resolving config or starting a gateway.
