# QwenPaw

[中文版](../../../zh/aw/agents/qwenpaw.md)

Use this guide to integrate QwenPaw (`2.2.2.post1` with AgentScope `2.0.10`
verified baseline) with AW via managed launch (`aw run`), native startup
(`aw instance setup`), or single-use tool approvals (`QwenPawApprovalPlugin`).
For application-owned startup with explicit `native_fallback` or deferred
`AfterOnlyPlugin`, see the [Python SDK](../deployment/python-sdk.md). Build AW
with the [integration tutorial](../integration.md) first, and run source
examples from `src/aw`.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed resident App | `QWENPAW_WORKING_DIR=... aw run --agent qwenpaw` | Resident scopes, `input.submit`, `tool.before`, `tool.after` (`replace_result`, `withhold_result`), `check_skill`, `compact.before`, private execution leases, idle `aw update` |
| Native App startup + idle updates | `aw instance setup --agent qwenpaw` + `qwenpaw app` | Keep native command; `.pth` bootstrap; idle `aw update` |
| Single-use tool approvals | `aw_sdk_qwenpaw.QwenPawApprovalPlugin` (`qwenpaw-tool-approvals`) | Disjoint `permission.request` (MCP Driver) and `tool.before` `ask` (Toolkit) approvals |

## Start QwenPaw

Prerequisites:

- Install QwenPaw with compatible dependencies and initialize its model
  configuration via QwenPaw.
- Set `QWENPAW_WORKING_DIR` to the initialized absolute directory.
- Keep event budgets within `1..55,000 ms`. ACP/TUI and multi-worker launches
  are rejected; `ask`/`approve` directives are unsupported under `aw run`.

1. Launch the
   [neutral QwenPaw example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.qwenpaw.yaml)
   from `src/aw`:

```bash
QWENPAW_WORKING_DIR=/absolute/qwenpaw-home target/debug/aw run \
  --config crates/aw-service/examples/aw.qwenpaw.yaml --agent qwenpaw \
  -- --host 127.0.0.1 --port 8096
```

2. Wait for the native Hooks ready message before sending App/API requests
   (requests arriving before the acknowledged startup receipt wait up to 30
   seconds before Agent construction).

### Resident behavior, strict output, Skill checks, and compaction

- **Plugin registration and isolation**: For standard pip/uv console scripts
  (including uv relocatable entrypoints), AW registers from a private temporary
  package via the native Registry, skipping the filesystem plugin sweep and
  keeping user `aw-native` plugins intact (custom entrypoints, `--reloadable`,
  and external startup use the native plugin loader with unique
  `aw-native-<uuid>` IDs). Even an empty policy installs resident admission and
  cleanup middleware. On QwenPaw `2.1.1b3`, managed startup uses uncached libc
  `realpath` during plugin isolation sweeps when available.
- **Execution order, offloading, and leases**: Before Hooks run forward; after
  Hooks unwind in reverse. Offloaded tools keep their Scope until generators,
  Hooks, and background completion callbacks finish; background HTTP output and
  next-request hints appear only after required callbacks succeed. Application
  credential extensions supply one
  [private execution lease](../../../../../src/aw/docs/design/en/adapters/private-execution.md)
  per reply with an idempotent redactor. Native permissions run before AW Hooks.
- **Native tool refusal**. A Coordinator `before` callback can raise
  `PermissionError` without an OS error number to refuse one tool call.
  QwenPaw skips the tool. AW sends a fixed error through the configured
  `tool.after` checks. The Agent can continue the reply. A permission error
  with an OS error number or an exception in `after` remains a Hook failure.
- **Result replacement and withholding**: Under `on_error: report`, a verified
  replacement Provider failure returns a fixed error without original output
  while the Agent continues. Structured Provider and boolean Hook
  `withhold_result` (ordinary resident launches only) and private execution
  suppress intermediate streaming chunks and emit one reviewed final chunk after
  all checks and cleanup (unmatched tools keep native streaming). Native Hook or
  lifecycle faults fence the Agent (cleanup timeout or uncertain release fences
  process-wide until restart; shutdown shares a 10-second drain budget).
- **`--reloadable` caveat**: Use `--reloadable` only if downstream acting
  middleware preserves tool name and call ID (resolve aliases before AW, or use
  ordinary resident mode). Upgrade Service, CLI, and plugin together and restart
  the App before enabling reloadable result replacement.
- **Skill checks (`check_skill`)**: Enable `check_skill` on `tool.before` for
  `Skill` via [Skill validation before loading](../providers/sec-core.md#validate-skills-before-loading)
  and authorize canonical source directories in `sec-core`.
- **Context compaction (`compact.before`)**: On managed `2.2.2.post1` resident
  replies, Scroll emits `compact.before` once before folding eligible completed
  tool results or summarizing a nonempty middle under automatic pressure (bare
  pressure checks stay silent); built-in AgentScope compaction emits on nonempty
  splits with trigger `unknown`. Both use native `reply_id` when available.
  Manual out-of-reply commands, forced Scroll eviction, custom managers, and
  independent SDK profiles are excluded.

## Separate HTTP startup and first protected work

Measure launch-to-HTTP, HTTP-to-Agent-ready, and first-Hook latency separately:
an open HTTP listener alone does not prove protected requests can run.

- When using the
  [sec-core first-use barrier](../providers/sec-core.md#overlap-backend-and-agent-startup),
  your supervisor can start the App without waiting for backend health and
  trigger scanner prewarm (only for capabilities used by active policy) after
  HTTP readiness on CPU-constrained containers.
- If App initialization itself runs protected operations, start `sec-core`
  independently of HTTP readiness so startup cannot deadlock, and defer only
  explicit prewarm. `aw run` does not start or supervise external backends.

## Keep the native App startup command

Prerequisites: Start AW Service first with `aw.yaml` whose `qwenpaw` target
`argv` matches your exact native command (including `--host` and `--port`). The
chosen `purelib` directory must belong to the current user with no group/other
write permission and no pre-existing AW activation files. Supports a single
native App process (no ACP, TUI, or multiprocessing).

1. From the directory containing `aw.yaml`, install the `.pth` activation
   module once (preserving any `sitecustomize`), export the bootstrap variable,
   and launch `qwenpaw app` normally:

```bash
QWENPAW_PYTHON=/absolute/qwenpaw-venv/bin/python
AW_STARTUP_DIR="$("$QWENPAW_PYTHON" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
aw instance setup --agent qwenpaw --directory "$AW_STARTUP_DIR" > aw-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("aw-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
export QWENPAW_WORKING_DIR=/absolute/qwenpaw-home
qwenpaw app --host 127.0.0.1 --port 8096
```

   Keep `AW_INSTANCE_BOOTSTRAP` in your service/shell environment. Mismatched
   native commands fail before App startup.

2. To update policy while idle, edit `aw.yaml`, pause dispatch, and run from
   another terminal:

```bash
aw service status --config aw.yaml
aw update --agent qwenpaw
```

3. To remove this integration, stop the App, delete the exact setup files listed
   in `aw-startup.json`, unset `AW_INSTANCE_BOOTSTRAP`, and restart.

### Native MCP permission hot-update notice

Stock QwenPaw `2.2.2.post1` can publish stale MCP permissions during concurrent
reloads. Native permission hot updates require a build containing the
[driver publication fix](https://github.com/kongche-jbw/QwenPaw/commit/6e7fb8a19ce61eca3b8dbc86d1818fc94b7252a8)
(see the unreleased Preview
[2.2.2.post1 backport](https://github.com/kongche-jbw/QwenPaw/commit/099f645819218256364e7d63ae35dce21e383bda)
and its
[wheel build script](https://github.com/kongche-jbw/QwenPaw/blob/099f645819218256364e7d63ae35dce21e383bda/scripts/wheel_build.sh)
to retain Console assets). On an unpatched build, change native MCP settings and
permissions only while the App is stopped.

## Check model requests

Use the standard pip or uv console script for the resident `aw run` App.
Install QwenPaw 2.2.2.post1, AgentScope 2.0.10, OpenAI Python 2.33.0 and
HTTPX 0.29.0. If AW cannot verify these versions at launch, it rejects
`model.before_request` at startup and on idle updates. Tool policies remain
available. Restart the App after you correct the installation.

For model policies, the plugin checks the versions again before Ready and
before each reply. If the versions change, the App rejects that reply.
Restore a tool-only policy to resume replies on the same Agent.
Select the OpenAI provider's
`OpenAIChatModelCompat` with its default asynchronous client for the primary
and any fallback model. Use a direct Chat Completions endpoint. Redirects
are disabled for checked sends.

Enable `model.before_request` for this Agent. To require a decision, set
`required: true` on the event and configure a matching Provider step with
`effects: [observe, block]` and `on_error: block`. An explicit denial stops
the attempt and its fallback. With `on_error: report`, AW reports a Provider
or callback failure and continues while the Scope is valid and time remains.
All callbacks for one send share a deadline. If time expires, AW applies
each remaining step's `on_error` without starting another callback.
A mandatory check failure stops the send. The same Agent can start the
next reply after cleanup.

Each send exposes the API, selected model, request ID, attempt number and
SHA-256 of the serialized body. The body stays with the native client.
QwenPaw keeps its native token accounting, retry and fallback behavior.
If a stream fails before the first token, each retry or fallback send is
checked again with the same request ID and a new attempt number.
Disabling the event restores native delivery on the next reply.

Coverage is limited to the resident Agent's main reply through `_call_model`,
including its retries and fallback. Compression summaries, title generation
and independent background clients outside that path are out of scope, as
are `--reloadable`, SDK attachment, custom clients and other APIs.

## Present single-use tool approvals

An application building its own QwenPaw `2.2.2.post1` / AgentScope `2.0.10`
agents can install `QwenPawApprovalPlugin` from `anolisa-aw-sdk-qwenpaw`.

Prerequisites:

- Compile the Descriptor with `--profile qwenpaw-tool-approvals`.
- Use built-in `OpenAIChatModel` for primary and fallback models (the plugin
  must be the only model-call middleware).
- Use a static Toolkit for foreground calls; ordinary tools matched by an
  enforcing `ask` step must implement `ToolBase.call` with standard
  `ToolBase.__call__` and an empty tool middleware chain.
- Give `permission.request` (MCP Driver tools) and `tool.before` `ask` (Toolkit
  tools) **disjoint** tool selectors (for example `native:qwenpaw:fixture__record`
  vs. `native:qwenpaw:record`; omitting a selector matches all tools, and
  overlapping prompt selectors fail Descriptor compilation, registration, and
  updates). External execution, state injection, dynamic MCP discovery, skill
  loaders, and post-permission input replacement are excluded.

1. Register the plugin once per App before constructing agents:

```python
from aw_sdk_qwenpaw import QwenPawApprovalPlugin

plugin = QwenPawApprovalPlugin.from_config(
    config_file, descriptor_file=descriptor_file,
    on_approval_requested=present, tool_cwd=effective_tool_directory,
)
plugin.register(api)
```

2. Implement both callbacks:
   - `effective_tool_directory(tool, arguments)`: Return the tool's absolute
     directory, `None` for directory-independent tools, or raise if unknown.
   - `present(request, cancel_event)`: Route by `sessionId` to the authorized
     user, display `toolCall.rawInputJson`, call ID, tool name, directory, and
     reason, return `allow_once`, `reject_once`, or `cancelled`, and withdraw
     the prompt on cancellation.

Runtime guarantees:

- Only the AW presenter can grant participating MCP `DriverCapabilityTool`
  requests (Console lists and push messages continue showing ordinary native
  requests; native denials, session stop, and timeouts still cancel managed
  requests).
- The plugin verifies original model argument text against the final call and
  Toolkit parser (rounded decimals, changed tools, or unverified directories stop
  execution). If native confirmation parks a reply, resume it in the same
  session to verify remaining Toolkit calls. Shadow and ordinary policy steps
  keep Service filtering and native dispatch.
