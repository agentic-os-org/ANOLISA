# Write custom Hooks

[中文版](../../../zh/aw/providers/hooks.md)

Use this guide to choose and wire a custom Hook rule in AW: a lightweight boolean script, an existing native framework command, or a structured `aw-provider/v1alpha2` Provider.

## Choose a Hook form

| Form | Protocol | When to use |
| --- | --- | --- |
| Boolean rule | `aw-hook/v1alpha1` (default) | Simple allow/block/observe script returning JSON `true` or `false` |
| Native command | `native-hook/v1alpha1` | Reuse an existing framework-specific Hook script unchanged |
| Structured Provider | `aw-provider/v1alpha2` | Return dynamic effects (`replace_input`, `replace_result`, `ask`) or validate private config |

All three forms obey shared event budgets, `match.tools` selectors, and Adapter capability limits.

## Boolean rules

A boolean rule reads one normalized tool event from stdin, prints JSON `true` or `false` to stdout (`<= 32` bytes), writes diagnostics to stderr, and exits `0`.

1. Save the script to an absolute path (for example `/absolute/check.py`):

```python
import json
import sys

event = json.load(sys.stdin)
print(json.dumps("AW_DENY_TEST" in json.dumps(event["tool"]["input"])))
```

2. Add the Provider and step under `spec` in your `aw.yaml` (or add a `hooks` entry in an `aw/v1alpha2` short policy; see [Configuration reference](../configuration.md)):

```yaml
providers:
  command:
    transport:
      type: stdio
      location: agent
      argv: [/usr/bin/python3, /absolute/check.py]
    timeout_ms: 1000
    max_output_bytes: 32
events:
  tool.before:
    enabled: true
    required: true
    steps:
      - id: check-command
        provider: command
        effects: [block]
        reason_code: demo_marker_denied
        on_error: block
```

- `true` applies the step's `effects`; `false` applies none.
- This example omits `reply`. A nonzero exit, a timeout, or empty, invalid or oversized output triggers `on_error`.
- To pass silently or explain a denial, first make sure that stderr on exit 2 is safe to show the caller. Set `reply: decision` on the command entry. Increase `max_output_bytes` if necessary. See [command Hook replies](../configuration.md#command-hook-replies).
- To generate a fresh config with a boolean rule, append `--provider command --check /usr/bin/python3 --effect block -- /absolute/check.py` to `aw config init` from [Installation](../../../../user-guide/en/aw/installation.md). Or follow the step-by-step walkthrough in [Configuration editor](../reference/configuration-editor.md).

## Reuse native commands

To reuse an existing framework Hook script:

1. Declare `protocol: native-hook/v1alpha1` and `config: {}` on the Provider.
2. Set `native: {}` and `on_error` on the step, omitting `operation` and `effects`.
3. Pass literal arguments in `transport.argv` (explicitly invoke `["/bin/sh", "-c", "..."]` if you need shell syntax).

Native commands receive raw framework callback stdin, and the Adapter interprets stdout and exit status (for example, Qoder exit `2` blocks a tool).

## Extend into a Provider

When you need structured effects or config validation, implement the [Provider protocol](protocol.md).
Verify every new rule for allow, block, failure, and cleanup using [Native behavior validation](../validation.md).
