# DeepSeek Harness

[中文版](../../../zh/aw/agents/deepseek-harness.md)

Use this guide to integrate DeepSeek Harness (`0.2.1-rc.5` on Linux with Node
`24.15.0` verified baseline) with AW under managed launch (`aw run`), a native
ACP process, or an application-owned Cordis Bridge. DSH keeps its model,
credentials, tool permissions, and profile configuration.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed headless launch | `aw run --agent dsh` | `input.submit`, `tool.before`, `tool.after` (`replace_result`, `withhold_result`), `security.violation`, `compact.before` |
| Native ACP CLI | `node --import @anolisa/aw-sdk-deepseek-harness/preload dsh --profile acp --patch "$PATCH"` + `aw connect --sdk-pid` | Late attach after ACP `initialize`; `tool.after` compression (Tokenless), `session.start`, `input.submit`, `tool.before` |
| Application-owned Cordis Bridge | `createDeepSeekBridge` (`deepseek-cordis-hooks` or `deepseek-cordis-approvals`) | Cooperative PID attach, `runTask` scoping, optional single-use Bash approvals |
| ACP session-close observer | `openDeepSeekAcpSession` (`@anolisa/aw-sdk-deepseek-harness/acp`) | Observe acknowledged `session.end` with `sessionEpoch` via `LanguageSource` |

### Context compaction (`compact.before`)

Managed DSH `0.2.1-rc.5` emits `compact.before` when the native session appends
`compaction/start` before summarization (standalone `compaction/prune` does not
trigger). Idle compaction reports `manual`; turn-owned compaction reports
`automatic` with the owning turn ID. Because observation uses the bounded
lifecycle queue, summarization may begin before a Provider finishes, and the
event carries metadata only. The cooperative ACP bridge does not install this
listener.

## Prepare and configure

1. Build AW with the [integration guide](../integration.md), install and
   initialize DSH in `DSH_HOME`, and prepare a Provider implementing
   [`aw-provider/v1alpha2`](../providers/protocol.md).
2. From `src/aw`, copy the
   [complete `sec-core` example](../../../../../src/aw/crates/aw-service/examples/aw.deepseek.yaml):

```bash
cp crates/aw-service/examples/aw.deepseek.yaml ./aw.yaml
```

3. Replace the Provider, CLI, and socket paths (start `sec-core` as described in
   the [sec-core guide](../providers/sec-core.md)), and set `spec.agents.dsh.argv`
   to your DSH executable and profile (`headless` passes text after `aw run --`
   as the task prompt).
4. To use a custom Provider instead of `sec-core`, replace `providers` and
   `events` under `spec` using operation names from that Provider's `describe`
   response:

```yaml
providers:
  policy:
    protocol: aw-provider/v1alpha2
    transport:
      type: stdio
      location: agent
      argv: [/absolute/path/to/provider]
    timeout_ms: 4500
    max_output_bytes: 4096
    config: {}
events:
  input.submit:
    enabled: true
    required: true
    steps:
      - id: check-input
        provider: policy
        operation: check_input
        effects: [observe, block]
        on_error: block
  tool.before:
    enabled: true
    required: true
    steps:
      - id: check-tool
        provider: policy
        operation: check_tool
        effects: [observe, block]
        on_error: block
  tool.after:
    enabled: true
    required: true
    steps:
      - id: transform-result
        provider: policy
        operation: transform_result
        effects: [observe, replace_result]
        on_error: report
  security.violation:
    enabled: true
    required: true
    steps:
      - id: check-final
        provider: policy
        operation: check_final
        effects: [observe, block]
        on_error: block
```

### Event boundaries and rc.5 constraints

| AW event | DSH boundary | Provider effect |
| --- | --- | --- |
| `input.submit` | `agent/pre-step` | Check submitted user text; `block` rejects submission |
| `tool.before` | `tools/pre-execute` | Check tool name and arguments; `block` prevents execution |
| `tool.after` | Post-execute or verified rc.5 publication boundary | Observe result, replace eligible text, or withhold on strict check failure |
| `security.violation` | After finalization, before top-level Session commit | Check final result; `block` withholds delivery |

- **`tool.before` (`observe`/`block` only)**: DSH `0.2.1-rc.5` freezes the
  argument snapshot before `tools/pre-execute`; its decision accepts allow,
  deny, cancel, or ask and cannot pass rewritten arguments to the executor, so
  `replace_input` is unavailable. ([Call scheduling](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/agent-loop/src/tool-calls.ts#L164-L170) · [Native decision](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/tools/src/index.ts#L599-L612) · [Approval reference](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/interaction/user-approval/src/index.ts#L117-L124))
- **Native `tools.guard`**: The DSH plugin registers `tools.guard` automatically
  to recheck the `tool.before` decision synchronously before execution without a
  second Provider call. Leave `events.tool.before.guard` unset in `aw.yaml`
  (unsupported by runtime admission).
- **Result replacement and final blocking**: `tool.after` replaces only a
  successful root call's single-text result. Managed `rc.5` runs native Bash
  replacements and strict routes after `finalizeContent`; if post-processing or
  finalization fails, the publication hook withholds unchecked results even in
  `report` mode (native cancellation and verified pre-execution refusals still
  deliver). Other tools' replacements run in `tools/post-execute`; enable
  `security.violation` (`on_error: block`) to check content added later by the
  native finalizer.

## Run and verify

1. From `src/aw`, validate, run, and check status:

```bash
target/debug/aw config validate --config ./aw.yaml
target/debug/aw run --config ./aw.yaml --agent dsh -- "Review this repository"
target/debug/aw service status --config ./aw.yaml
```

2. Verify four behaviors: allowed call, before-tool denial (zero execution),
   post-tool replacement, and blocked top-level final result (model and CLI
   receive only a withheld error result).
3. Stop the on-demand Service when finished:
   `target/debug/aw service stop --config ./aw.yaml`.

## Connect to a native ACP process

Prerequisites: DSH `0.2.1-rc.5` with matching `@anolisa/aw-sdk` and
`@anolisa/aw-sdk-deepseek-harness` installed in the Node project launching DSH.
For post-tool compression, start from the
[Tokenless post-tool configuration](../../../../../src/aw/crates/aw-service/examples/aw.deepseek-tokenless-post.yaml).
Keep `AW_CONFIG` and `AW_DESCRIPTOR` in a directory owned by the DSH user with
mode `0600`, and regenerate the Descriptor after any policy change.

1. Validate `aw.yaml` and compile the `deepseek-cordis-hooks` Descriptor:

```bash
umask 077
aw config validate --config "$AW_CONFIG"
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
```

2. Save this Cordis patch JSON, replace both file paths with literal absolute
   paths (env vars like `$AW_CONFIG` are not expanded), and set `PATCH` to its
   absolute path:

```json
[
  {"insert": [{
    "id": "aw-deepseek",
    "name": "@anolisa/aw-sdk-deepseek-harness",
    "config": {
      "configFile": "/srv/dsh/aw/aw.yaml",
      "descriptorFile": "/srv/dsh/aw/descriptor.json"
    }
  }]},
  {"id": "agent-loop", "inject": ["awDeepseek"]},
  {"id": "acp", "inject": ["acpAppStartup", "agentLoop"]}
]
```

3. Configure your ACP client to launch DSH with the result-gate preload (this
   lets `session/new` run right after `initialize`, before AW attaches):

```bash
node --import @anolisa/aw-sdk-deepseek-harness/preload \
  ./node_modules/.bin/dsh --profile acp --patch "$PATCH"
```

4. After ACP `initialize`, set `DSH_PID` to the DSH child PID and attach under
   the same user:

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$DSH_PID" --timeout-ms 5000
```

5. Verify `result.state` is `completed`, then send `session/prompt`. (A DSH
   process started without the patch returns
   `sdk_control_application_not_found`.)

ACP runtime notes:

- Each turn opens its AW Task at `agent/pre-step` and releases it after
  `turn/end` (an early prompt waits up to 5 seconds by default). If configured,
  `session.start` runs once on the first admitted turn via `bridge/runTask`.
- **Working directory caveat**: AW passes the DSH session directory at turn
  admission; Bash `workdir` and the native `working_directory` tool can change
  the directory mid-turn while AW re-reads it only at the next turn. Use
  absolute paths in path-based policies.
- In the Tokenless post-tool example, an eligible native Bash command runs once
  and the follow-up model turn receives the compressed output without retry.

## Application-owned Cordis Bridge

Prerequisites: Matching builds of AW, `sec-core` Provider, `@anolisa/aw-sdk`,
and `@anolisa/aw-sdk-deepseek-harness`. Keep the published `rc.5` tools module
external if bundling your Bridge, and preload it before any DSH import.

1. Compile the Descriptor and start your Bridge with the preload:

```bash
umask 077
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
node --import @anolisa/aw-sdk-deepseek-harness/preload bridge.mjs
```

2. Install the plugin in your profile boot callback and inject `awDeepseek` into
   `agent-loop` (starts the SDK listener asynchronously so the Bridge can report
   readiness before AW attaches):

```js
import { createDeepSeekBridge } from "@anolisa/aw-sdk-deepseek-harness";

const aw = await createDeepSeekBridge({
  configFile: process.env.AW_CONFIG,
  descriptorFile: process.env.AW_DESCRIPTOR,
});
const context = await bootProfile(ctx => ctx.plugin(aw.plugin));
```

3. Attach by the Node Bridge PID and verify `completed`:

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$BRIDGE_PID" --timeout-ms 5000
```

4. Wrap each full asynchronous turn—including `followup()`, `whenIdle()`, and
   pending child drain—in `aw.runTask(sessionId, work, { cwd, signal })`.

Bridge behavior:

- **Task scoping and timeouts**: One run is admitted per session
  (`attachTimeoutMs` defaults to 5000 ms); concurrent sessions hold independent
  snapshots; sessions without an active Task are denied; child sessions with
  distinct IDs need their own binding. Cordis disposal closes the listener.
  `session.start` runs before `work` on the first admitted Task (`bridge/runTask`;
  managed launches record `agent/created`).
- **Disconnect safety**: If attachment times out, turns without `input.submit`
  can continue as text while tools and guarded submissions fail locally. After
  connection loss, an admitted turn keeps its selectors, allows unrelated tools,
  denies guarded tools before dispatch, and turns unchecked results into a tool
  error without retrying. The next turn picks up recovery automatically.
- **Ordering and Bash output masking**: Application `tools/post-execute`
  sanitizers and DSH's `finalizeContent` run before AW checks the materialized
  result prior to `tools/result`, Session history, and model delivery. For a
  successful foreground root `bash` result where `content[0].text` matches
  `value.stdout.text`, `sec-core` scans the full result (including stderr,
  metadata, and extra contexts) and masks both fields together. With
  `on_error: withhold_result`, scan failures, divergent sensitive fields, or
  incomplete strict checks return a fixed error with zero original content.
  Matching replacement failures return a fixed tool error even under `report`;
  report-only observer failures preserve native delivery.

## Single-use Bash approvals

The `deepseek-cordis-approvals` profile covers top-level agent-loop `bash` on
DSH `0.2.1-rc.5` alongside native `approval`, `workingDirectory`, and preloaded
`tools`. Unattended managed headless and ordinary Cordis Descriptors reject
required approval policies.

1. In `$AW_CONFIG`, scope `permission.request` (and any `tool.before` `ask`
   step) exclusively to `native:deepseek-harness:bash`, then validate the
   configuration:

```yaml
permission.request:
  enabled: true
  required: true
  match: {tools: ["native:deepseek-harness:bash"]}
  approval_timeout_ms: 30000
  steps: []
```

```bash
aw config validate --config "$AW_CONFIG"
```

2. After finalizing `$AW_CONFIG`, compile the read-only `0400` approval
   Descriptor so its SHA-256 matches the exact configuration bytes:

```bash
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config "$AW_CONFIG" --agent dsh \
    --profile deepseek-cordis-approvals > "$staged"
  install -m 0400 "$staged" "$AW_DESCRIPTOR"
)
```

3. Start the Bridge with that matched pair and pass `onApprovalRequested` to
   `createDeepSeekBridge`. Display tool, effective `cwd`, reason, requested
   permissions, and verbatim `toolCall.rawInputJson`, return `allow_once`,
   `reject_once`, or `cancelled`, and dismiss the UI when the signal aborts
   (native denials still veto AW grants).
   - **Direct Cordis host**: Install `bridge.plugin`, disable one-shot
     `headless-runner`, and wrap turns with `runTask`.
   - **ACP host**: Run a dedicated, unconnected `@agentclientprotocol/sdk`
     `1.4.0` `ClientApp` in the **same process** as the Bridge and DSH ACP
     plugin, pass `acpClient`, install the plugin, connect the client, then
     attach AW:

```js
const acpClient = client({ name: "business-host" });
const bridge = await createDeepSeekBridge({
  configFile, descriptorFile, acpClient, onApprovalRequested: present,
});
await ctx.plugin(bridge.plugin);
const connection = acpClient.connect(clientStream);
// After AW attaches and ACP creates the session:
await bridge.runTask(sessionId, () => connection.agent.request(
  methods.agent.session.prompt, { sessionId, prompt }, { cancellationSignal: signal },
), { cwd, signal });
```

Approval checks: The companion reads raw JSON from `tool/call`, checks every
value against frozen arguments, and rechecks the resolved directory before Bash
launches. Duplicate keys (including Unicode escapes), JS-rounded integers such
as `9007199254740993`, missing evidence, and unverified directories block the
call before presentation or execution (`1000.5`, whitespace, and Unicode keys
are preserved).

## Coverage

With `security.violation` enabled, the Adapter verifies the published DSH
`0.2.1-rc.5` Agent-loop build and stops on mismatch. Ordinary entrypoints do not
gate by version; verify Web, SDK, ACP, and custom profiles via
[native acceptance](../validation.md). The final check covers headless top-level
model, Session, and CLI delivery (nested/PTC results and direct
`ToolRuntime.execute` do not cross it; same-process `tools/result` observers run
earlier). Because DSH's `skill` tool exposes only its name, `check_skill` fails
admission.

## Observe an application-owned ACP session closing

On DSH `0.2.1-rc.5` with ACP SDK `1.4.0`, configure an `sdk` target with
`session.end` (`observe`, `on_error: report`), using coordinated builds of AW,
`@anolisa/aw-sdk`, and `@anolisa/aw-sdk-deepseek-harness` that support
`sessionEpoch` (earlier `0.2.2` core SDKs silently ignore `sessionEpoch`).

```js
import { openDeepSeekAcpSession } from "@anolisa/aw-sdk-deepseek-harness/acp";

await source.withSession({ sessionId: "acp-owner" }, async observer => {
  const params = { cwd: process.cwd(), mcpServers: [] };
  const active = await openDeepSeekAcpSession(connection.agent, observer, params);
  await active.close();

  const resumed = await openDeepSeekAcpSession(connection.agent, observer, { ...params, sessionId: active.sessionId });
  await resumed.close();
});
```

Keep one ACP connection responsible for the session and close each activation
through its handle. Resuming an active ID fails; racing resumes after close
grant one activation and return an ACP error to the other; a successful resume
keeps the native ID with a fresh AW epoch. Rejected closes propagate the ACP
error without emitting an observation; observation failures after a successful
close are reported by the helper.
