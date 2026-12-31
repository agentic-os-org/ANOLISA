# UserAgent task configuration

Every runner and the trace converter read `user_agent` from `task.yaml`.
`src/ce_runner/user_agent_config.py` normalizes the block once so malformed YAML
values behave consistently across all consumers.

| Field | Accepted values | Default |
| --- | --- | --- |
| `enabled` | boolean `true` (only literal `true` enables dialogue) | `false` |
| `persona` | string | `""` |
| `max_rounds` | non-negative integer (`null` or missing uses default) | `8` |

Normalization rules:
- Non-mapping `user_agent` values are ignored and treated as disabled with defaults.
- `enabled` values `"false"`, `"true"`, `1`, `0`, and `null` are disabled; only boolean `true` enables dialogue.
- Non-string `persona` values become `""`.
- `max_rounds` values `"2"`, `2.5`, `true`, `false`, negative integers, and other non-integers become `8`; `0` is valid and skips reply rounds.
- Malformed `max_rounds` values are normalized even when disabled so later trace conversion or direct agent calls cannot raise `TypeError` or `ValueError` while comparing rounds.

Consumers:
- `agent.run_agent_with_user_agent` uses `persona` and `max_rounds`.
- `batch_runner._run_batch` and `sandbox.execute_task_sandbox` use `enabled` plus `ua_config["api_key"]` to select the dialogue entrypoint.
- `session_trace_converter.convert_session_to_trace` uses `enabled` and `max_rounds` for `user_agent_max_rounds`, `user_agent_rounds`, and `user_agent_done`.
