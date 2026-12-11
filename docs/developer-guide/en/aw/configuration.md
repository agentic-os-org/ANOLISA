# AW configuration reference

[中文版](../../zh/aw/configuration.md)

This reference describes the fields accepted by the current configuration
validator. For a starter file, current availability and the intended Agent
workflow, begin with the [user guide](../../../user-guide/en/aw/index.md).

The [bundled schema](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/configuration-v1alpha1.schema.json)
defines the public shape. Rust validation also checks references and relationships
between fields. The local Host performs Provider discovery and admission; the
selected Adapter performs its native preparation checks before binding. Framework
versions are recorded as runtime metadata. `aw config validate` checks the schema,
references and capability combinations without requiring installed frameworks.
`aw run` checks the installed entrypoint and its native registration contract;
Plugin and SDK bridges require readiness receipts. SDK factories and callbacks
check their required interfaces and protocol fields. Qoder CLI uses native command
Hooks without a startup receipt.
See [verified combinations](native-agents.md) for the native test baselines.
For a working four-framework example, start with the [integration walkthrough](integration.md).

## Short capability policy (opt-in)

Use `aw config init --short` to create an `aw/v1alpha2` user policy and its
separate deployment binding. Select the capabilities to enable in the user-owned file.

```yaml
apiVersion: aw/v1alpha2
providers:
  sec-core:
    shell_scan: enforce
  tokenless:
    tool_output_compression: best_effort
```



Select capabilities by their installed Provider ID. An empty `providers: {}` map
enables no capabilities. The optional `hooks` map appends local commands or
bound Provider operations at the named event. For example:

```yaml
hooks:
  tool.before:
    - id: local-guard
      command: ["/etc/aw/hooks/check"]
      tools: ["shell"]
      mode: enforce
```

The generated binding defaults to the policy filename with the extension
replaced by `.deployment.json`, such as `aw.deployment.json` beside `aw.yaml`.
Use `--binding FILE` when a deployment stores it elsewhere. The binding schema is
[aw-deployment/v1alpha1](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/schemas/deployment-v1alpha1.schema.json),
with these fields:

| Field | Contract |
| --- | --- |
| `configuration` | Complete bound `aw/v1alpha1` configuration containing target argv, Provider transports and backend locations; its `spec.events` must be empty |
| `capabilities.<provider>` | Snapshot of the installed Provider capability manifest |
| `targets.<id>.shell_tools` | Application- or entrypoint-bound `{native_name, provider_name, input_pointer}` list; accepted only by Adapters that explicitly permit target mappings, currently AgentScope, Codex and generic `sdk` |

The Adapter catalog supplies default Shell mappings and authorized result slots.
The same declarations drive native selectors, Provider command extraction and
native result projection. AgentScope applications bind their actual Toolkit
Shell tool once. Codex deployments select string `/command` or cooperative `/cmd`
through the target binding; command arrays and `apply_patch` are not silently
classified as Shell commands.

For a generic SDK target, bind the name passed to the two tool callbacks.
For example, a tool named `run_shell` with input `{"command":"pwd"}` uses
`{native_name: run_shell, provider_name: run_shell, input_pointer: /command}`.
The current target-bound dialects pass that name unchanged to the Provider.
Several targets can share an Adapter and bind different Shell tools.
A LanguageSource using output compression must opt into result replacement
(`replace_result=True` in Python or `replaceResult: true` in JavaScript).
A ProfileSource must declare that effect on its tool-after seam.

Provider packages install `capabilities.json` under `share/aw/providers/<provider>/`.
Each manifest declares allowed modes, a tool class, event-operation bindings and
private configuration. Initialization snapshots the manifest for offline compilation.
A `tool.after` binding can declare `optional_tool_input: true` if it accepts
tool identity and output without the full arguments. When every consumer opts in
and there is no before or permission step, Hermes, Pi, DeepSeek Harness and Qoder SDK
replace argument projections above 256 KiB with `{"aw_input_omitted":true}`.
The native tool receives the original arguments. Refresh the deployment snapshot
to adopt a changed Provider manifest.
Shell mappings substitute `$shell_tools` and `$input_pointer` in the Provider template.
A local Shell hook selects tools by name. Targets may use different argument
paths for the same name unless a shared Provider template needs a single path.

Each manifest binding ID is local to its capability. The compiler normally
emits `provider.capability.binding` as the step ID. It uses a digest for ambiguous
or long names and for steps split across target groups.
Use `aw config show --agent TARGET` to look up the effective IDs.

Shell scanning binds only `tool.before` to `scan_code`. Masking binds only
`tool.after` to `scan_tool_output`. Compression accepts only `best_effort` and
binds `tool.after` to `post_tool`. An event with an enforced step is required.
A policy containing only optional steps selects native fallback. A failed optional
replacement delivers the original result and reports the fault. An enforced
replacement withholds unchecked results. The single result replacement always
runs last. Among the other steps, enforced Provider steps precede enforced
custom steps and optional steps. Conflicting replacement claims fail validation.

Add local commands and operations from a bound Provider in the same policy.
This example runs a blocking command for the target’s shell tools and records reads
through the deployment’s `metrics` Provider.

```yaml
hooks:
  tool.before:
    - id: check-shell
      command: ["/opt/hooks/check-shell"]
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

A local command uses the AW boolean hook protocol. Its executable must be an
absolute path. Use `tools: ["*"]` for all tools. A native user hook may rewrite
arguments on an ungoverned tool. A selected enforced pre-tool check protects the
arguments through dispatch. The Host records an optional Provider’s failed
discovery and omits its routes for that task.

`aw config validate` validates the user document without a binding. When the
default or explicit binding is present, it also validates expansion and reports
`policy_source_sha256`, `policy_mapping_sha256`, `provider_versions` and the
`config_revision` of the effective JSON. `aw config show --agent TARGET` reports
the target's projected Hook requirements and effective revision. Descriptor and
service revisions use the expanded bytes; the original policy digest remains
separate. Legacy documents retain their original raw-byte revision.

## Document fields

The only accepted envelope is `apiVersion: aw/v1alpha1`,
`kind: AWConfiguration`, `metadata: {name: ...}` and `spec: {...}`.
The earlier flat `api_version`/`name` design draft is not accepted or migrated.
`status`, installed bindings, revisions and capabilities are not user input.
All fields below are inside `spec` unless stated otherwise.

| Field | Contract |
| --- | --- |
| `metadata.name` (outside `spec`) | Configuration identity; 1 to 128 ASCII letters, digits, `.`, `_` or `-` |
| `daemon.startup` | `on_demand` starts or reuses the matching service; `external` requires an existing service; validation starts neither |
| `daemon.endpoint`, `daemon.state_dir` | Required nonempty strings; `auto` selects a private configuration-specific location; explicit paths must be absolute and agree on `aw.sock` |
| `execution.guarantee` | Only `native_hook`; no OS, final or protected guarantee |
| `execution.explicit_hooks` | The short-policy compiler sets this to `true` to subscribe only to configured Hooks. An empty policy installs no default tool observers. Omitting this field preserves the Adapter’s default observations. |
| `execution.default_event_budget_ms` | Required positive shared event budget, not a fresh budget for each step |
| `audit.enabled`, `audit.payload` | This revision requires `true` and `metadata_only`; the service persists execution metadata |
| `agents.<id>.adapter` | `qwenpaw`, `qoder`, `qoder-sdk`, `openclaw`, `deepseek-harness`, `hermes`, `pi`, `claude-sdk`, `codex`, `agentscope` or `sdk`; recognition is not runtime certification |
| `agents.<id>.shutdown_grace_ms` | External-signal shutdown grace, 1..120000 ms, default 2000; see [lifecycle](deployment/lifecycle.md) |
| `daemon.limits` | Resident service concurrency limits; see [capacity settings](deployment/lifecycle.md#concurrent-service-budgets) |
| `agents.<id>.argv` | Nonempty executable/argument array; first element must be nonempty; no implicit shell or interpolation |
| `agents.<id>.qoder.sequential` | Optional boolean for `adapter: qoder`; marks generated native groups as sequential; false does not override other matching groups |
| `providers.<id>.protocol` | Defaults to invoke-only `aw-hook/v1alpha1`; explicit `aw-provider/v1alpha2` retains structured messages, `native-hook/v1alpha1` retains native callback bytes |
| `providers.<id>.transport` | `{type: stdio, location: agent, argv: [...]}`; runs a one-shot process in the bound Agent context |
| `providers.<id>.timeout_ms` | Positive per-invocation ceiling; runtime must also cap it by the event's remaining budget |
| `providers.<id>.max_output_bytes` | Positive stdout ceiling enforced by the command executor |
| `providers.<id>.config` | Required opaque JSON object for structured Providers; native Hooks require an empty object; boolean Hooks omit it or use an empty object |
| `events.<name>.enabled` | Required boolean for a declared event; omitted events are disabled |
| `events.<name>.required` | Defaults to `false`; a disabled event cannot be required |
| `events.<name>.budget_ms` | Optional positive override of the default event budget |
| `events.<name>.approval_timeout_ms` | Human wait on `tool.before` or `permission.request`, 100–300000 ms, default 60000 ms |
| `events.<name>.steps` | Required ordered array; an empty array invokes no Provider |
| `events.<name>.match.agents`, `steps[].match.agents` | Optional nonempty list of distinct target names declared in `spec.agents`. Omit to select every target at that level. |
| `events.tool.before.match.tools`, `events.tool.after.match.tools` | Optional nonempty selector array; omitted means all native tools; `['*']` cannot be mixed with exact selectors |
| `events.tool.before.guard` | Parsed and checked as a `security.violation` reference; currently rejected by runtime admission, so omit it from configurations |
| `steps[].id`, `steps[].enabled` | ID unique within its event; enabled defaults to `true` |
| `steps[].provider` | Declared Provider ID whose protocol must match the step form |
| `steps[].match.tools` | Optional tool selector array for a tool-before/after step; intersects the event selector; omitted means all tools |
| `steps[].operation` | Defaults to `invoke` for boolean Hooks (the only supported value); structured Providers require an explicit operation checked against discovery |
| `steps[].native` | Empty object selecting native callback execution; mutually exclusive with `operation` and `effects` |
| `steps[].effects` | Required nonempty unique list; all requested on a boolean match, an admitted upper bound for structured Providers; omit for native steps |
| `steps[].reason_code` | Optional match reason for boolean Hooks only; 1–128 ASCII letters, digits, `.`, `_` or `-` |
| `steps[].on_error` | `report`, `block` or `withhold_result`, constrained by event timing |

Agent/Provider IDs and step/operation names use the same syntax as
`metadata.name`. Numeric limits are integers from 1 through 4,294,967,295.
There are at most 128 Agents, Providers or steps per event, and 128 arguments
per executable. Empty arguments after the executable are preserved. NUL bytes
are rejected in executable arguments and endpoint/directory strings.

Public objects reject unknown fields. Provider `config` alone accepts private
fields. Missing Provider references and duplicate step IDs are errors even in
disabled steps, so enabling a step does not uncover a hidden reference typo.
Defaults are documented behavior, not values inserted into the parsed document.

## Claude SDK model gateway

The per-target `claude_sdk.model_transport` setting defaults to `relay`. The relay checks
tool identity and result order on the model connection. Set it to `direct` to let a trusted
Claude CLI use its configured gateway. Both modes enforce the HTTP host grants below and
retain AW Hook and managed MCP admission.

The resident Claude Python SDK worker's `ModelRelay` requires TLS outside
`localhost`, `127.0.0.1` and `::1` by default. A one-shot foreground worker
on the same target uses the native client or `CheckedClient` directly, so its
requests bypass this relay policy. To use a trusted HTTP gateway, add this section to its existing
`adapter: claude-sdk` target under `spec.agents`.

```yaml
claude_sdk:
  allow_plaintext_http_hosts: ["llm-gateway.internal:8080"]
```

The empty list grants no additional hosts. A name without a port matches any port
on that host. An entry with a port matches only that port (HTTP defaults to 80).
ASCII DNS names match case-insensitively. A trailing dot is significant:
`gateway.internal.` and `gateway.internal` require separate grants. Use a literal IPv4
or IPv6 address for an IP gateway and brackets for IPv6 with a port. Wildcards,
CIDRs and URLs are rejected by `aw config validate`.

Point the native `ANTHROPIC_BASE_URL` at the gateway. HTTP sends model credentials
and request data in plaintext. The relay honors `HTTP_PROXY` and `NO_PROXY`.
Set `NO_PROXY=llm-gateway.internal` for a direct connection to the example gateway.

Restart the worker after changing the list. For `ResidentClaude.from_config` with a
Deployment Descriptor, regenerate it from the same configuration and install it
read-only (for example, mode `0400`) before starting the worker. Remove the grant
and redeploy to restore the relay’s TLS requirement for that host.

## Qoder SDK execution assets

Set these fields under `agents.<id>.qoder_sdk` for a `qoder-sdk` target.
Omit them when the application needs no execution extensions.

| Field | Integration and limits |
| --- | --- |
| `sites` | Nonempty unique list of `global` and/or `cn`; the first entry is the default. Omitted: `[global]`. Install the selected SDK packages in the application directory. |
| `command_wrappers` | Up to 16 grants for native Bash consumers. Each is `{path, sha256}` with an absolute regular-file path and a 64-character lowercase hexadecimal SHA-256. |
| `runtime_preloads` | Up to 16 grants with the same file shape, for trusted Worker imports. |
| `runtime_launchers` | Up to 16 `{path, sha256}` grants for Pilot/runtime wrappers; available for ordinary resident Queries. |
| `declarative_plugins` | Default `false`; admit snapshots of local role, Agent, command and skill assets on ordinary resident Queries using managed daemons. |

Each granted file is limited to 16 MiB. Keep wrappers and preloads immutable in
the image. AW verifies files before SDK probing and rechecks them for each Query;
a mismatch rejects startup. These limits count installed assets, not lifetime
Queries or tool calls. Changing assets or sites requires a worker restart.

The Bridge accepts `awSite: "global"` or `"cn"` in `startDaemon`,
`createQuery().options` and `createSdkMcpServer`. Omitted Query sites inherit the
managed daemon's site; an explicit different site is rejected.

### Worker imports

On `startDaemon`, `executableArgs` accepts paired `--import` arguments naming
admitted preload paths. `pathToQoderCLIExecutable`, if provided, must identify
the selected SDK package's official Worker or an admitted `runtime_launchers` file
on ordinary resident Queries. AW rejects other executable and
transport replacements. Direct Queries reject `executableArgs` because the pinned
Worker-thread transport ignores it; use a managed daemon for imports.

### Declarative plugin snapshots

With `declarative_plugins: true`, pass local plugin roots through native
`options.plugins: [{type: "local", path: "/absolute/plugin"}]`. Use metadata
manifests and declarative Markdown. Agent `tools` selections are supported.
AW rejects executable plugin Hooks, MCP/settings redirection, shell interpolation,
`permissionMode`, `allowed-tools`, and skill/command `context` or `agent`
frontmatter. Unknown or ambiguous frontmatter and symlinks are rejected.
Use managed SDK Hooks or MCP factories for executable behavior.

| Snapshot resource | Per-Query limit |
| --- | --- |
| Files and directories across all plugin roots | 10,000 entries |
| Total content | 128 MiB |
| Directory depth below each root | 64 |

AW forces `skills.disableShellExecution: true` and confirms native settings
before releasing the first prompt. Direct Queries reject this profile because
they cannot confirm the effective settings. Reloadable launches reject plugin
snapshots and command wrappers before SDK probing. This profile was verified with
SDK 1.0.56 / Worker 1.1.78. Other releases must retain the native settings and
cleanup interfaces; revalidate on SDK upgrades.

After confirmed native and callback drain, AW removes snapshots. Unconfirmed
cleanup retains snapshots and scope ownership; inspect the failure and restart
the worker. Native command consumers additionally require explicit approval and
completion acknowledgement; see the [Qoder SDK factory](agents/qoder-sdk.md#native-bash-command-consumers).

## Default boolean hooks

Omitting a Provider's `protocol` selects `aw-hook/v1alpha1`. Its step omits
`operation` or declares `invoke`; the Host performs local admission and makes
no `describe`/`validate_config` calls. The command receives only the normalized
event and returns one JSON boolean with exit 0. AW projects the step's effects
and optional reason code on true, and no effects on false, retaining request
correlation internally. Nonzero exit, timeout, incomplete stdin, invalid or
oversized output remains a failure governed by `on_error`. Stdout is capped at
32 bytes as well as the configured output ceiling. Existing explicitly declared
structured and native protocols keep their behavior. See the
[boolean script example](providers/hooks.md).

## Native commands and runtime support

Native steps use `native: {}` and a `native-hook/v1alpha1` Provider. They run
without `describe` or `validate_config`, receive the exact native callback input
and return byte output and exit status to the Adapter. They do not claim
structured AW effects. Nonzero exits remain native results for CLI dialects; Pi treats nonzero/signal
exits and invalid native directives as callback failures under `on_error`, alongside
deadline or output-limit errors. A native command
written for one framework is not automatically portable. Current Qoder callback
callback bytes remain the original across the native AW registrations. An admitted
structured input replacement updates the Host view used by later policy/native
steps; arbitrary native command rewrites and approval flows retain their existing
restrictions. Changed input is
rejected and handled through the affected step's `on_error`.

For Claude SDK `PreToolUse`, a native command's exit-0
`hookSpecificOutput.permissionDecision: deny` uses the same veto path as exit 2,
including its optional reason and early-event closure. This does not enable
native approvals or input rewrites.

Static validation and the `aw-provider`, `aw-core` and `aw-host` libraries admit
`session.start` and `session.end` (`observe`), `input.submit` and `turn.stop`
(`observe`/`block`), `tool.before` (`observe`/`block`/`ask`/`replace_input`),
`tool.after` (`observe` or a single final structured `replace_result`), and
`security.violation` (`observe`/`block` where an Adapter provides a checked
delivery boundary), plus native steps on `tool.before` and `tool.after`.
Built-in Agent capability profiles and `aw run` dispatch currently cover
`input.submit`, `tool.before`, `tool.after` and `security.violation`;
`session.start`, `session.end` and `turn.stop` await native Source wiring.
Boolean/native steps cannot request structured input or result replacement. Qoder CLI maps tool Hooks to
`PreToolUse` and successful `PostToolUse`; failed tools are not yet connected.
Other recognized events, guards and stronger execution guarantees
are not admitted at runtime. Qoder, Qoder SDK, OpenClaw, QwenPaw, Hermes, Pi, Claude SDK, Codex CLI and explicit AgentScope factories have launch Adapters;
their verified baselines, entrypoints and
after-event coverage are listed in the [native Agent reference](native-agents.md).

## Events, effects and tool selection

All targets share the same 16 event names under `spec.events`. Adapter admission checks each selected entrypoint for the requested event, effects and failure action. The common Provider contract also defines metadata for model sends and context compaction. Native profiles must verify these boundaries before enabling their events. [Model sends and context compaction](providers/protocol.md#model-sends-and-context-compaction)

Implementation status is in the [16-Hook overview](../../../user-guide/en/aw/capabilities.md#16-common-hooks).
See the [capability matrix](../../../user-guide/en/aw/capabilities.md#hook-support-matrix)
for Adapter effect support.

| Event | Meaning |
| --- | --- |
| `session.start` | Session creation, load or restore |
| `input.submit` | Input reaches a native submission point |
| `tool.before` | Tool intent before native execution |
| `tool.after` | A native tool completion, including reported failures |
| `permission.request` | The host requests a permission decision |
| `compact.before` | Before context compaction |
| `compact.after` | Native compaction result |
| `subagent.start` | Native subagent startup |
| `subagent.stop` | Native subagent stopping point |
| `turn.stop` | Task stop check, not proof of success |
| `session.end` | Native session end |
| `model.before_request` | Model request at a verified sending boundary |
| `runtime.observed` | Trusted runtime registration |
| `runtime.exited` | Trusted root runtime exit observation |
| `security.violation` | Final tool-result check for the verified DeepSeek Harness Agent loop |
| `coverage.changed` | Change in observed integration coverage |

DeepSeek Harness maps an independent `security.violation` event to the
Agent-loop result after `finalizeContent` and before Session commit. It permits
`observe`/`block` and leaves result replacement to `tool.after`. The optional
`events.tool.before.guard` reference remains unsupported by runtime admission.
Other Adapters require their own verified result boundary before enabling this event.

Runtime admission supports `session.start` and `session.end` observation,
`input.submit` and `turn.stop` observation/blocking, `tool.before`
observation/blocking/input replacement, `tool.after` observation/result replacement,
and DeepSeek Harness `security.violation` observation/blocking.
A logical `replace_input` runs first. A post-permission execution handoff runs
last on targets that support it. Both require fail-closed checks throughout the
before chain. A presenter-equipped target can admit explicit `ask` on
`tool.before` and `permission.request`. A native permission prompt proceeds to
the presenter after its configured checks pass. Rejection, cancellation or
expiry blocks further steps. An allowed `tool.before` resumes the same event and
can hand off a terminal `replace_input` to the caller.

`on_error: block` passes static validation for `input.submit`, `tool.before`, `permission.request`,
`turn.stop`, `compact.before`, `model.before_request`, and the verified DeepSeek Harness `security.violation` result
boundary; runtime admission requires Adapter support for blocking on that event
(`session.start`, `session.end` and `compact.after` accept `report` only).
`withhold_result` is valid only after a tool. `report` records a failure and
continues. Withholding requires a verified model-consumption boundary; replacing
a history entry is insufficient. Required redaction must not use `report`.
The service enforces these requirements at admission and execution. Ordinary
Qoder SDK and QwenPaw resident launches declare `withhold_result` for structured Provider
and boolean Hook after steps. Reloadable launches and native-command steps reject it.

An event applies only to its selected targets. A step must also match its own
target and tool selectors. If all enabled steps are filtered out for a target,
AW omits the event for that target. An enabled event with `steps: []` still
requires Hook support on its selected targets.

Both tool events and their steps accept `match.tools`. Active `input.submit`,
`session.start`, `session.end`, `turn.stop`, `model.before_request` and compaction events and steps reject it. A step runs only when
the tool matches both lists; entries within one list are alternatives. Omitting
either selector, or using `["*"]`, selects all tools at that level. Lists must
be nonempty and unique; `*` must stand alone. The rule applies to structured
Providers, boolean Hooks and native commands.

Selectors are case-sensitive `*`, `bash`, `file_read`, `file_write`, or
`native:<adapter>:<exact-name>`. Standard names match normalized
`event.tool.name`. Native selectors match the registered Adapter ID in
`event.agent.adapter` and the retained `event.tool.native_name`; the Adapter ID
is separate from the configured target name. For example, `native:qoder:Bash`
selects Qoder's exact `Bash` name. There are no regex or glob patterns; `*` is the
only wildcard. Provider-private tool mappings remain independently configured.

Before startup, AW projects event and step selectors for the selected Adapter, excluding steps whose intersection is provably empty. Only remaining steps participate in Provider preparation and effect admission; structure and references are still checked across the complete configuration.
`aw config validate` reports projected-out steps for each target. `aw config validate --json` uses `result.projected_out_steps` with target, event and step_id.
OpenClaw after normalizes `bash`, `apply-patch` and `cron` to `exec`, `apply_patch` and `automations`; native_name retains the callback's original name.

Selection occurs in the shared Host after callback normalization, binding checks
and the once-only step claim. An unmatched step completes with `kind: skipped`,
no effects and no invocation process. It still validates the normalized event,
checks cancellation and the shared deadline, and retains step order, correlation
and completion accounting. Enabled structured Providers still complete
`describe` and `validate_config` during preparation, even when a later tool
does not match.

A skipped or neutral step grants no permission. Native denial and pending
permission requests retain precedence; unsupported argument rewrites remain
rejected. A Tokenless PreTool suggestion requires a fresh call through selected
security steps and native permission checks. PostTool replacement remains one
final authorized text slot, preserving the native envelope and failure status.

`required: false` cannot authorize dropping an active control effect or its
failure action. Runtime admission checks every enabled step against
Provider declarations, implementation and native capabilities, and rejects
unsupported required controls. Optional unavailable observation sources must be
reported explicitly. Parsing alone does not perform that admission.

## Parsing and compatibility

The parser accepts one UTF-8 YAML or JSON document, bounded to 4 MiB before and
after expansion and nesting depth 32. Duplicate keys, non-string mapping keys,
custom YAML tags, merge keys, non-finite numbers and multiple documents fail.
Ordinary aliases are expanded within those limits. JSON input follows the same
YAML scalar resolution: an exponent spelling such as `1e3` arrives as
float-typed `1000.0`, which the schema's integer type accepts. A JSON starter
document mirrors the YAML starter at
[aw.minimal.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-config/examples/aw.minimal.json).
Decimal integer scalars outside both the signed and unsigned 128-bit ranges are
rejected rather than rounded into floats, including scalars tagged `!!float`.
Use exponent/decimal notation for floating-point values and quoted strings for
exact large identifiers. This does not expand the existing integer value range.

Diagnostics include field
paths or source locations and constraints without echoing field values.

This alpha configuration is separate from existing capability wire records and
their Schema IDs/digests. Do not pass Provider configuration through the
integer-only wire canonicalizer. No native files are installed or changed by
this validator; rollback restores configuration compatible with the selected binary.
