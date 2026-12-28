# AW configuration reference

[中文版](../../zh/aw/configuration.md)

This reference defines the `aw/v1alpha2` short policy, `aw/v1alpha1` full configuration schema, Adapter-specific extensions, and admission rules enforced by `aw config validate` and runtime startup.
For starter recipes, begin with the [user guide](../../../user-guide/en/aw/index.md); for verified framework baselines, see [native Agents](native-agents.md).

## Choose a configuration format

| Format | Files | Best for | Schema |
| --- | --- | --- | --- |
| **`aw/v1alpha2` short policy** | `aw.yaml` + sibling `aw.deployment.json` | Standard capability intent (`enforce` / `best_effort`) and custom `hooks` without repeating paths | `aw.yaml`: [configuration-v1alpha2.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/configuration-v1alpha2.schema.json) · `aw.deployment.json`: [deployment-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/deployment-v1alpha1.schema.json) |
| **`aw/v1alpha1` full configuration** | Single `aw.yaml` (`kind: AWConfiguration`) | Full control over `spec.daemon`, `spec.agents`, `spec.providers`, and `spec.events` | [configuration-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/configuration-v1alpha1.schema.json) |

For a full configuration or a short policy with a deployment binding, `aw config validate` checks the schema, cross-references, and capability combinations offline. You can run these checks without installed frameworks.
If the default binding is absent and you omit both `--binding` and `--against`, AW checks only the short policy schema. Before launch, specify `--binding FILE` to require expansion. Validation fails if the specified file is missing or the binding is a broken symbolic link.
`aw run` checks installed entrypoints and registration contracts; plugin and SDK bridges also verify readiness receipts (Qoder CLI uses native command Hooks without a startup receipt).

## Short capability policy (opt-in)

Generate an `aw/v1alpha2` policy and its sibling deployment binding with `aw config init --short`:

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
  tokenless:
    tool_output_compression: best_effort
```

- Reference installed Providers by ID (`providers: {}` enables no Provider capabilities).
- Optionally add `hooks` to run local commands (absolute path) or bound Provider operations on named events (`tools: ["*"]` matches all tools):

```yaml
hooks:
  tool.before:
    - id: check-shell
      command: ["/opt/hooks/check-shell"]
      reply: decision
      timeout_ms: 1500
      effect: block
      reason_code: shell_denied
      tools: [shell]
      mode: enforce
  tool.after:
    - id: measure-read
      provider: metrics
      operation: measure
      effects: [observe]
      tools: ["native:qoder:Read"]
      mode: best_effort
```

### Deployment binding (`aw.deployment.json`)

By default, AW loads the sibling `<policy-stem>.deployment.json` (override with `--binding FILE`):

| Field | Contract |
| --- | --- |
| `policy_file` | Optional policy filename, including the extension. `aw config init --short` records this name. AW rejects a different filename during default lookup. Explicit `--binding FILE` selection skips this check. |
| `configuration` | Complete `aw/v1alpha1` config with target argv, Provider transports, and backend paths; `spec.events` must be empty |
| `capabilities.<provider>` | Offline snapshot of `share/aw/providers/<provider>/capabilities.json` (refresh binding when Provider manifests change) |
| `targets.<id>.shell_tools` | `{native_name, provider_name, input_pointer}` mappings; accepted only by Adapters allowing target mappings (`agentscope`, `codex`, `sdk`) |

Key short-policy compilation rules:

- **Tool mappings**: Built-in Adapters supply default Shell mappings and authorized result slots. AgentScope binds its Toolkit Shell tool once; Codex selects `/command` or `/cmd` explicitly (command arrays and `apply_patch` are never auto-classified as Shell); generic `sdk` binds exact callback tool names (e.g. `{native_name: run_shell, provider_name: run_shell, input_pointer: /command}`). `LanguageSource` using compression must enable `replace_result=True` / `replaceResult: true`; `ProfileSource` must declare that effect on its `tool.after` seam.
- **Large input omission** applies when every `tool.after` consumer declares `optional_tool_input: true` and the policy has no `tool.before` or `permission.request` steps. AW preserves exact argument snapshots (`raw_input_json`) for validation. For other inputs, if the encoded JSON exceeds `256 KiB`, AW sends `{"aw_input_omitted":true}` in `event.tool.input` to the Provider. Hermes, Pi, DeepSeek Harness, and Qoder SDK also reduce the projection before they send the callback to AW. The native tool receives the original arguments.
- **Capability bindings and ordering**
  - `shell_scan` calls `scan_code` at `tool.before`. At `tool.after`, `sec-core.tool_output_mask` calls `scan_tool_output` and `tokenless.tool_output_compression` calls `post_tool`. Compression accepts only `best_effort`.
  - You can enable masking and compression on the same target. Steps without `replace_result` inspect the original result. AW runs enforced Provider steps first, then enforced custom steps, then optional steps.
  - AW runs `replace_result` steps last. It follows the declaration order in `providers`, then the list order in `hooks.tool.after`. Each matching step receives the latest checked result.
  - An `enforce` replacement failure withholds the result and skips later replacements. A skipped step, an empty effect list, or a recoverable `best_effort` Provider failure preserves the previous replacement.
- AW sets **`required: true`** in the expanded policy only if the event has an `enforce` step and every target that matches a step also matches an `enforce` step. If Pi matches an `enforce` step and OpenClaw matches only a `best_effort` step, the shared flag is `false`. Pi still requires the event.
- **Step IDs & revisions**: Step IDs default to `<provider>.<capability>.<binding>` (or a digest when ambiguous/long/split); inspect with `aw config show --agent TARGET`. When a binding is present, `aw config validate` validates expansion and reports `policy_source_sha256`, `policy_mapping_sha256`, `provider_versions`, and `config_revision`.

## Explicit `aw/v1alpha1` templates

To generate explicit steps, run `aw config init` without `--short`. For Provider templates, set `AW_TEMPLATE_DIR` to the absolute path of the unpacked Provider archive’s `templates/` directory.

| Goal | `aw config init` option | Guide |
| --- | --- | --- |
| Launch an Agent (empty policy) | No template | [Installation](../../../user-guide/en/aw/installation.md) |
| Compress tool output | `--template "$AW_TEMPLATE_DIR/tokenless.json"` | [Tokenless](../../../user-guide/en/aw/tokenless.md) |
| Check tool commands | `--template "$AW_TEMPLATE_DIR/sec-core.json"` | [Security](../../../user-guide/en/aw/security.md) |
| Enable both | `--template "$AW_TEMPLATE_DIR/sec-core-tokenless.json"` | [Tokenless](../../../user-guide/en/aw/tokenless.md) · [Security](../../../user-guide/en/aw/security.md) |

### Qoder and OpenClaw template behavior

- **OpenClaw only**: Use `tokenless-openclaw.json` or `sec-core-tokenless-openclaw.json`.
- **Qoder + OpenClaw (`tokenless.json`)**: Rewrites Qoder commands in place and gives OpenClaw a block-and-retry suggestion.
- **Qoder + OpenClaw (`sec-core-tokenless.json`)**: Scans both Shell tools before execution while keeping the per-Agent Tokenless behavior above.
- **Qoder + OpenClaw (`sec-core-tokenless-openclaw.json`)**: Scans both Shell tools and uses block-and-retry for both Agents.

Pass `--prefix` with the Provider installation prefix and supply backend paths, sockets, and checksums via `--template-var`.
`PROVIDERS_DIR` selects installed Provider binaries independently of the AW CLI prefix. For namespaced or relocated data installs, also pass `--template-var "CAPABILITIES_DIR=/absolute/path/to/aw/providers"`.
`--provider` accepts only `none` or `command`. The generator supports Qoder and OpenClaw. See [integration guides](native-agents.md) for SDK applications and other Agents.

## Document fields

The `aw/v1alpha1` envelope requires `apiVersion: aw/v1alpha1`, `kind: AWConfiguration`, `metadata: {name: ...}`, and `spec: {...}`. Flat legacy keys and runtime `status` fields are rejected. All fields below belong inside `spec` unless noted.

| Field | Contract |
| --- | --- |
| `metadata.name` (outside `spec`) | 1–128 ASCII letters, digits, `.`, `_`, `-` |
| `daemon.startup` | `on_demand` (start or reuse) or `external` (must already run); validation starts neither |
| `daemon.endpoint`, `daemon.state_dir` | Set each field to `auto` or an absolute path without `..` components. The endpoint must be `<state_dir>/aw.sock` and use fewer than 108 bytes. AW derives either path from the other. If both fields are `auto`, the launcher selects a private directory for the configuration. |
| `execution.guarantee` | `native_hook` only |
| `execution.explicit_hooks` | Set to `true` by the short-policy compiler to subscribe only to configured Hooks (omit to keep Adapter default observers) |
| `execution.default_event_budget_ms` | Required positive shared event budget (not reset per step) |
| `audit.enabled`, `audit.payload` | Fixed to `true` and `metadata_only` |
| `agents.<id>.adapter` | `qwenpaw`, `qoder`, `qoder-sdk`, `openclaw`, `deepseek-harness`, `hermes`, `pi`, `claude-sdk`, `codex`, `agentscope`, or `sdk` |
| `agents.<id>.shutdown_grace_ms` | `1..120000` ms, default `2000`; see [Lifecycle](deployment/lifecycle.md) |
| `daemon.limits` | Resident concurrency limits; see [Concurrent service budgets](deployment/lifecycle.md#concurrent-service-budgets) |
| `agents.<id>.argv` | Nonempty executable + args array (no shell expansion) |
| `agents.<id>.qoder.sequential` | Optional boolean for `adapter: qoder`; marks generated native groups sequential |
| `providers.<id>.protocol` | Default `aw-hook/v1alpha1` (command); `aw-provider/v1alpha2` (structured); `native-hook/v1alpha1` (raw bytes) |
| `providers.<id>.reply` | Only `aw-hook/v1alpha1` accepts `decision`. Omit this field to require a boolean. |
| `providers.<id>.transport` | `{type: stdio, location: agent, argv: [...]}` |
| `providers.<id>.timeout_ms` | Positive per-call ceiling (also capped by remaining event budget) |
| `providers.<id>.max_output_bytes` | Positive stdout ceiling |
| `providers.<id>.config` | Required opaque JSON object for structured Providers; `{}` for native Hooks; omit or `{}` for command Hooks |
| `providers.<id>.include_process_identity` | Set `true` to share the verified [root process identity](providers/protocol.md#root-process-identity) with this structured Provider. Omit to disable. |
| `events.<name>.enabled` | Required boolean for declared events (omitted = disabled) |
| `events.<name>.required` | Defaults to `false`. A disabled event cannot be required. An applicable enabled event is required for a target if this flag is `true` or any applicable step has `assurance: enforce`. |
| `events.<name>.budget_ms` | Optional positive override of default event budget |
| `events.<name>.approval_timeout_ms` | Human approval wait on `tool.before` / `permission.request`: `100..300000` ms, default `60000` |
| `events.<name>.steps` | Required ordered array (`[]` invokes no Provider) |
| `events.<name>.match.agents`, `steps[].match.agents` | Optional nonempty list of distinct `spec.agents` keys (omit for all targets) |
| `events.tool.before.match.tools`, `events.tool.after.match.tools` | Optional nonempty selector array (omit or `["*"]` for all; `*` cannot mix with exact selectors) |
| `events.tool.before.guard` | Rejected at runtime admission; omit |
| `steps[].id`, `steps[].enabled` | Unique ID within event; `enabled` defaults to `true` |
| `steps[].provider` | Declared Provider ID matching step protocol |
| `steps[].match.tools` | Optional tool selector array intersecting the event selector |
| `steps[].operation` | Default `invoke` for command Hooks; required operation name for structured Providers |
| `steps[].native` | `{}` for native command execution (mutually exclusive with `operation` and `effects`) |
| `steps[].effects` | Nonempty unique list (omitted for native steps) |
| `steps[].reason_code` | Optional command Hook reason code (1–128 chars `[A-Za-z0-9._-]`) |
| `steps[].on_error` | `report`, `block`, or `withhold_result` (constrained by event phase) |

Limits: numeric fields accept `1..4294967295`; at most 128 Agents, Providers, steps per event, or argv items; NUL bytes are rejected; public objects reject unknown fields (only `providers.<id>.config` accepts private fields); references and duplicate step IDs are checked even on disabled steps.

## Event budgets

All steps in an event share one budget. The caller can impose an earlier deadline.

- For an `aw/v1alpha2` short policy, set `configuration.spec.execution.default_event_budget_ms` in the deployment binding. AW adds the timeouts of the steps in each event and caps the sum at 55000 ms. It uses the larger of this sum and the deployment default. The sum excludes process cleanup.
- For an `aw/v1alpha1` configuration, set `spec.execution.default_event_budget_ms`. Use `spec.events.<name>.budget_ms` to override it for one event.

Before a `best_effort` step starts, AW reserves the timeout of each pending mandatory callback that matches the current tool and event. For a mandatory decision, AW also reserves the executor timeout for each active route in `obligations`. If any mandatory callback remains, AW reserves another 1250 ms to stop the optional process.

The optional step can use only the remaining time, up to its own timeout. If no time remains, AW reports a timeout without starting the process.

In this example, an optional `tool.after` command observes the result before a mandatory replacement. The command has the default timeout of 1000 ms. The caller allows 10000 ms.

| Deployment default | Replacement timeout | Event budget | Time available to the command |
| ---: | ---: | ---: | --- |
| 5000 ms | 4000 ms | 5000 ms | None. The command cannot start. |
| 5000 ms | 5000 ms | 6000 ms | None. The command cannot start. |
| 7000 ms | 5000 ms | 7000 ms | Up to 750 ms |

## Claude SDK model gateway

`agents.<id>.claude_sdk.model_transport` defaults to `relay` (verifying tool identity and result ordering on model connections); set `direct` to let a trusted Claude CLI connect to its configured gateway directly. Both modes enforce HTTP host grants and retain AW Hook and managed MCP admission.

By default, resident Claude Python `ModelRelay` requires TLS outside `localhost`, `127.0.0.1`, and `::1` (one-shot foreground workers bypass the relay). To allow a trusted HTTP gateway on an `adapter: claude-sdk` target:

```yaml
claude_sdk:
  allow_plaintext_http_hosts: ["llm-gateway.internal:8080"]
```

- Entries without a port match any port; entries with a port match only that port (default HTTP port `80`).
- ASCII DNS names are case-insensitive, trailing dots are distinct (`gateway.internal.` vs `gateway.internal`), IPv6 with port requires brackets, and wildcards/CIDRs/URLs fail validation.
- Point `ANTHROPIC_BASE_URL` at the gateway (note: HTTP transmits credentials and requests in plaintext). The relay honors `HTTP_PROXY` and `NO_PROXY` (set `NO_PROXY=llm-gateway.internal` for direct access).
- Restart the worker after edits. If using `ResidentClaude.from_config` with a Deployment Descriptor, regenerate the descriptor and install it read-only (e.g. `0400`) before restart.

## Qoder SDK execution assets

Configure under `agents.<id>.qoder_sdk` when using execution extensions (omit if unused):

| Field | Contract and limits |
| --- | --- |
| `sites` | Unique list of `global` and/or `cn` (first is default; omitted = `[global]`); install matching SDK packages |
| `command_wrappers` | Up to 16 `{path, sha256}` grants (absolute regular file, `<= 16 MiB`, 64-char lowercase hex SHA-256) for native Bash consumers |
| `runtime_preloads` | Up to 16 `{path, sha256}` grants for trusted Worker `--import` preloads |
| `runtime_launchers` | Up to 16 `{path, sha256}` grants for Pilot/runtime wrappers on ordinary resident Queries |
| `declarative_plugins` | Default `false`; admits snapshots of local role/Agent/command/skill assets on ordinary resident Queries with managed daemons |

AW verifies granted files before probing and on each Query; changing assets or `sites` requires a worker restart.
Bridge methods (`startDaemon`, `createQuery().options`, `createSdkMcpServer`) accept `awSite: "global" | "cn"` (omitted Query site inherits the managed daemon's site).

### Worker imports

On `startDaemon`, `executableArgs` accepts paired `--import` preload paths. `pathToQoderCLIExecutable` may point only to the official Worker or an admitted `runtime_launchers` file on ordinary resident Queries. Direct Queries reject `executableArgs`; use a managed daemon.

### Declarative plugin snapshots

With `declarative_plugins: true`, pass `options.plugins: [{type: "local", path: "/absolute/plugin"}]`.
AW admits metadata manifests, declarative Markdown, and Agent `tools` selections, and rejects executable plugin Hooks, MCP/settings redirection, shell interpolation, `permissionMode`, `allowed-tools`, `context`/`agent` frontmatter, unknown frontmatter, and symlinks.

| Snapshot resource | Per-Query limit |
| --- | --- |
| Files and directories across all plugin roots | `10,000` entries |
| Total content size | `128 MiB` |
| Directory depth below each root | `64` |

AW enforces `skills.disableShellExecution: true` before the first prompt (verified on SDK `1.0.56` / Worker `1.1.78`; direct Queries and `--reloadable` reject this profile). Snapshots are removed after confirmed drain; if cleanup fails, inspect and restart the worker. See [Native Bash command consumers](agents/qoder-sdk.md#native-bash-command-consumers).

<a id="default-boolean-hooks"></a>

## Command Hook replies

An `aw/v1alpha2` `hooks` entry with `command` uses `aw-hook/v1alpha1`. Only command entries accept `timeout_ms` (integer from 1 to 55000, default 1000). The event deadline still applies. In `aw/v1alpha1`, omit `providers.<id>.protocol` and use the default operation `invoke`. AW skips `describe` and `validate_config`.

Read one normalized event as JSON from stdin. By default, the command must print one JSON boolean and exit with code 0. The stdout limit is 32 bytes. Empty output or a nonzero exit triggers `on_error`. AW keeps stderr private.

To enable the replies in the table, set `reply: decision` on the short policy command entry or under `providers.<id>` in the full configuration. The stdout limit increases to 65536 bytes. A lower `max_output_bytes` applies to both formats. Empty output in the table can contain ASCII whitespace.

| Exit | stdout | Effect |
| --- | --- | --- |
| 0 | Empty, `false` or `{"decision":"allow"}` | No effect. Native checks still apply. |
| 0 | `true` | Apply the admitted effects with the step's reason code, if set. |
| 0 | `{"decision":"block","reason":"Command denied","reason_code":"denied"}` | Request a block. Both reason fields are optional. |
| 2 | Empty | Request a block. AW trims UTF-8 stderr and uses any remaining text as the reason. Limit stderr to 65536 bytes. |

Only `block` accepts a nonblank `reason` string and a `reason_code` override (1 to 128 characters in `[A-Za-z0-9._-]`). AW rejects extra or duplicate fields. The short policy uses the Hook ID as the default code. Use only text safe to show the caller in a reason or exit-2 diagnostic.

A block requires an admitted `block` effect. For `input.submit`, set `mode: enforce` and `effect: block`. For `tool.before`, `enforce` defaults to `block`. A block on an observation step, invalid output, any other exit status or a timeout triggers `on_error`. On timeout or cancellation, AW stops the command process group. See the [boolean Hook example](providers/hooks.md).

## Native commands and runtime support

Steps with `native: {}` and `protocol: native-hook/v1alpha1` receive raw native callback bytes without `describe`/`validate_config` and return raw output and exit status.
CLI dialects treat nonzero exits as native results; Pi treats nonzero/signal exits and invalid directives as callback failures under `on_error`. On Claude SDK `PreToolUse`, exit `0` with `hookSpecificOutput.permissionDecision: deny` follows the same veto path as exit `2`.
Structured `replace_input` updates the Host view for later steps; unauthorized argument mutations fail under `on_error`. Boolean and native steps cannot request structured input/result replacement.

## Events, effects, and tool selection

All targets share the 16 event names under `spec.events` (see [16 common Hooks](../../../user-guide/en/aw/capabilities.md#16-common-hooks), [Hook support matrix](../../../user-guide/en/aw/capabilities.md#hook-support-matrix), and [Model sends and context compaction](providers/protocol.md#model-sends-and-context-compaction)):

| Event | Meaning |
| --- | --- |
| `session.start` | Session creation, load, or restore |
| `input.submit` | User input at native submission boundary |
| `tool.before` | Tool intent before native execution |
| `tool.after` | Native tool completion (including reported failures) |
| `permission.request` | Host permission decision request |
| `compact.before` | Before context compaction |
| `compact.after` | Native compaction result |
| `subagent.start` / `subagent.stop` | Native subagent startup / stop |
| `turn.stop` | Turn stop check (not proof of task success) |
| `session.end` | Native session close |
| `model.before_request` | Model request at verified send boundary |
| `runtime.observed` / `runtime.exited` | Trusted runtime registration / root exit |
| `security.violation` | Final tool-result check (e.g. verified DeepSeek Harness Agent loop after `finalizeContent`) |
| `coverage.changed` | Change in observed integration coverage |

### Failure actions and selector rules

- **`on_error`**: `block` passes validation on `input.submit`, `tool.before`, `permission.request`, `turn.stop`, `compact.before`, `model.before_request`, and verified `security.violation` (`session.start`, `session.end`, `compact.after` allow `report` only). `withhold_result` is valid only on `tool.after` and requires a verified model-consumption boundary (ordinary Qoder SDK and QwenPaw accept it; `--reloadable` and native steps reject it). Required redaction must never use `report`.
- **Approval and input replacement**: Logical `replace_input` runs first; post-permission handoff runs last (both require fail-closed before chains). Presenter-equipped targets admit `ask` on `tool.before` and `permission.request`.
- **Tool selectors (`match.tools`)**: Valid on tool-bearing events (`tool.before`, `tool.after`, `permission.request`, and `security.violation`). Validation rejects `match.tools` on `input.submit` and on active non-tool events (`session.start`, `turn.stop`, `session.end`, `model.before_request`, `compact.before`, and `compact.after`). Supported case-sensitive tokens: `*` (alone), `bash`, `file_read`, `file_write`, or `native:<adapter>:<exact-name>` (no regex/glob); both event and step lists must match. When QwenPaw enables both `permission.request` and `tool.before` `ask` approval paths, they must select disjoint tools. Steps provably excluded for a target are projected out before startup and listed in `aw config validate --json` under `result.projected_out_steps`. Unmatched runtime steps record `kind: skipped` (granting no permission). OpenClaw `tool.after` normalizes `bash`, `apply-patch`, and `cron` to `exec`, `apply_patch`, and `automations` while retaining `native_name`.
- **Target selectors (`match.agents`)**: If all enabled steps are filtered out for a target, AW skips that event for that target; an enabled event with `steps: []` still requires Hook support. `required: false` never drops active control effects or failure actions.

## Parsing and compatibility

- Accepts one UTF-8 YAML or JSON document (`<= 4 MiB` before and after alias expansion, max depth `32`). See [aw.minimal.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/examples/aw.minimal.json).
- Rejects duplicate keys, non-string keys, custom YAML tags, merge keys, non-finite numbers, multiple documents, and decimal integers outside signed/unsigned 128-bit ranges (even with `!!float`; use decimal/exponent notation for floats and quoted strings for huge IDs).
- Diagnostics report field paths and constraints without echoing private values. Never pass Provider config through the integer-only wire canonicalizer. Validation modifies no native files.
