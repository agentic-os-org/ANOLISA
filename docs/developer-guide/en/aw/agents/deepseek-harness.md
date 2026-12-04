# DeepSeek Harness

[中文版](../../../zh/aw/agents/deepseek-harness.md)

DeepSeek Harness uses the same AW policy under `aw run` and in a native ACP process with the AW Cordis plugin. The Adapter
converts DSH input and tool callbacks into AW events; a Provider decides
whether to observe, block, or replace a result. DSH retains its model,
credentials, tool permissions, and profile configuration. Native headless and ACP tool calls
have been verified on Linux with DSH 0.2.1-rc.5 and Node 24.15.0.

Managed DSH 0.2.1-rc.5 can observe `compact.before` when the native session appends `compaction/start` before summarization. A standalone `compaction/prune` emits no observation. AW forwards the transaction ID and any owning turn. Idle compaction is manual and turn-owned compaction is automatic. Observation uses the bounded lifecycle queue, so summarization may start before a Provider finishes. The marker does not expose the selected messages, so this event carries metadata only. The cooperative ACP bridge lacks this session listener.

## Prepare and configure

Build AW using the [integration guide](../integration.md), then install and
initialize DSH with its model and credentials in `DSH_HOME`. Prepare a Provider
that implements [`aw-provider/v1alpha2`](../providers/protocol.md). The
repository's [complete configuration](../../../../../src/aw/crates/aw-service/examples/aw.deepseek.yaml)
uses sec-core as one example. To use it directly, replace the Provider, CLI,
and socket paths and start the backend as described in the
[sec-core guide](../providers/sec-core.md). Another Provider can supply the same events.

From the repository's `src/aw` directory, copy the example:

```bash
cp crates/aw-service/examples/aw.deepseek.yaml ./aw.yaml
```

Set `spec.agents.dsh.argv` to the actual DSH executable and the business
profile. The example uses `headless`; task text after `aw run` is passed as
that profile's application argument.

To use another Provider, replace `providers` and `events` under `spec` in the
same `aw.yaml`. The operation names below show where to configure them; use
names declared by that Provider's `describe` response and fill `config` with
its settings.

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

At startup AW calls the Provider's `describe` and `validate_config` methods
and checks its declared operations, events, and effects. Each runtime step
receives a normalized event and returns candidate effects, which the Adapter
adopts in DSH:

| AW event | DSH boundary | Provider effect |
| --- | --- | --- |
| `input.submit` | `agent/pre-step` | Check submitted user text; `block` rejects that submission |
| `tool.before` | `tools/pre-execute` | Check the tool name and arguments; `block` prevents execution |
| `tool.after` | Post-execute or verified rc.5 publication boundary | Observe the result, replace eligible text, or withhold it on a strict check failure |
| `security.violation` | After finalization, before top-level Session commit | Check the final result; `block` withholds delivery |

DSH 0.2.1-rc.5 supports `observe` and `block` on `tool.before`. It streams model argument fragments and records the assistant message and tool call before entering `tools/pre-execute`. The tool runtime freezes an argument snapshot. Native approval refers to the displayed call by its ID. For a valid call passing the remaining native guards, approval delivers the snapshot to the executor once and rejection prevents execution. A model-stream wrapper covers model output only. Cordis applications and nested tools can dispatch directly.

Approval can show the original arguments. The missing interface for `replace_input` is at execution. The rc.5 pre-execute decision accepts allow, deny, cancel or ask, and the execution wrapper can change only the abort signal. Same-call replacement requires DSH to accept new arguments for that call and pass them to the native executor. [Call scheduling](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/agent-loop/src/tool-calls.ts#L164-L170) · [Native decision](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/core/tools/src/index.ts#L599-L612) · [Approval reference](https://github.com/deepseek-ai/deepseek-harness/blob/b830ec950faba0a46dda564be3e2d854afed94f1/packages/interaction/user-approval/src/index.ts#L117-L124)

For final-result blocking, the Provider must inspect the complete
`security.violation` result and return `block` on a violation;
`on_error: block` also withholds the result on a check failure. `tool.after`
can replace only a successful root call's single-text result. Managed rc.5
checks native bash replacements and strict routes after `finalizeContent`.
For protected calls, native value and block decisions also need the materialized
result. If post-processing or finalization fails, the verified rc.5 publication
hook withholds unchecked results even in `report` mode. Native cancellation and
verified pre-execution refusal can still reach the caller. Older managed builds
lack this publication hook.

Ordinary managed replacements for other tools run during `tools/post-execute`.
Use `security.violation` to check content the native finalizer adds afterwards.

The DSH plugin also registers native `tools.guard`. It synchronously rechecks
the `tool.before` decision before execution and denies a call that another
plugin allowed by bypassing the pre-execute listener. It makes no second
Provider call. The AW configuration field `events.tool.before.guard` is a
separate reference that runtime admission does not yet support; leave it unset.

## Run and verify

From `src/aw`, run:

```bash
target/debug/aw config validate --config ./aw.yaml
target/debug/aw run --config ./aw.yaml --agent dsh -- "Review this repository"
target/debug/aw service status --config ./aw.yaml
```

`aw config validate` checks the configuration; `run` also performs Provider admission,
plugin registration, and actual Hook calls. Exercise an allowed call,
before-tool denial, post-tool replacement, and final-result denial. A denied
tool must not execute. For a blocked headless top-level final result, the model
and CLI receive only a withheld error result. To stop the on-demand AW service,
run `target/debug/aw service stop --config ./aw.yaml`.

## Connect to a native ACP process

A DSH 0.2.1-rc.5 ACP client can launch its usual CLI with an AW Cordis plugin. Install matching builds of `@anolisa/aw-sdk` and `@anolisa/aw-sdk-deepseek-harness` in the Node project that launches DSH. For result compression, copy the [Tokenless post-tool configuration](../../../../../src/aw/crates/aw-service/examples/aw.deepseek-tokenless-post.yaml), set its binary and state paths, and keep the AW configuration and descriptor in a directory owned by the DSH user. Set `AW_CONFIG` and `AW_DESCRIPTOR` to their absolute paths and use mode 0600 for both files. Regenerate the descriptor after editing the policy.

```bash
umask 077
aw config validate --config "$AW_CONFIG"
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
```

Save this JSON as a Cordis patch and set `PATCH` to its absolute path. Replace both sample paths with the same absolute paths used above. Cordis loads the package root's named `name`, `inject` and `apply(ctx, options)` exports. The plugin reads `options.configFile` and `options.descriptorFile` literally. A value such as `$AW_CONFIG` in the JSON is not expanded.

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

The ACP transport keeps the profile’s `acpAppStartup` dependency and waits for `agentLoop` to register the agent factory. The client can then send `session/new` immediately after `initialize`, even before AW attaches. Configure the ACP client to launch this command from the Node project. This starts the installed DSH CLI with the result gate preloaded in its own Node process.

```bash
node --import @anolisa/aw-sdk-deepseek-harness/preload \
  ./node_modules/.bin/dsh --profile acp --patch "$PATCH"
```

After ACP `initialize`, set `DSH_PID` to the PID of the running DSH child and attach from the same user account.

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$DSH_PID" --timeout-ms 5000
```

When `result.state` is `completed`, send `session/prompt` to the new session. Each native turn opens its AW Task at `agent/pre-step`, before the first model request, and releases it after the matching `turn/end`. A first prompt arriving before attachment waits for admission, up to five seconds by default. If configured, `session.start` runs once on the first admitted turn through `bridge/runTask`. Applications submit ordinary ACP prompts. A DSH process started without the plugin returns `sdk_control_application_not_found` on PID attachment. Restart it with this profile patch to register it.

**Working directory.** At admission, the plugin passes the current DSH session directory to `runTask`. Providers use that directory for the entire turn. Bash can override it for one call with `workdir`. The native `working_directory` tool can also change the session directory for subsequent calls. AW reads the session directory again at the next turn.

A relative path can therefore refer to different files in Bash and the Provider. Use absolute paths for path-based policies. If a Provider must resolve paths exactly as each tool does, this ACP profile does not support that requirement.

The example runs Tokenless only on `tool.after`. For an eligible native bash result, the original command executes once and the first follow-up model request receives the compressed tool result for that call. The prompt needs no retry.

## Application-owned Cordis Bridge

Build AW, the sec-core Provider, the core npm SDK and the optional
`@anolisa/aw-sdk-deepseek-harness` package from the same candidate. Use the
Bridge process's normal workspace and credentials. Set `AW_CONFIG` and
`AW_DESCRIPTOR` to absolute paths in a directory owned by the Bridge user.
Compile the descriptor during deployment and preload the published rc.5 tools
module before any DSH imports. Keep that module external when bundling the Bridge.

```bash
umask 077
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-hooks > "$AW_DESCRIPTOR"
node --import @anolisa/aw-sdk-deepseek-harness/preload bridge.mjs
```

Add the plugin to the existing profile preparation callback and inject
`awDeepseek` into the agent-loop entry. Installation starts the SDK control
listener asynchronously. The Bridge can report application readiness before AW attaches.

```js
import { createDeepSeekBridge } from "@anolisa/aw-sdk-deepseek-harness";

const aw = await createDeepSeekBridge({
  configFile: process.env.AW_CONFIG,
  descriptorFile: process.env.AW_DESCRIPTOR,
});
const context = await bootProfile(ctx => ctx.plugin(aw.plugin));
```

Use the Node Bridge PID in the controller.

```bash
aw connect --config "$AW_CONFIG" --sdk-pid "$BRIDGE_PID" --timeout-ms 5000
```

With a configured `session.start` observer, the first admitted Task for each native session ID invokes the observer before `work`. Later Tasks for that ID reuse the session. The Bridge records `bridge/runTask` as the seam because a cached Cordis agent can predate Task admission. Managed launches observe `agent/created`.

If attachment times out, a turn without configured input checks can continue
as text. Until a Task has a policy, the Bridge denies tool calls locally and
rejects submissions that require input checks. After a connection loss, an
admitted turn keeps its own selectors. Unrelated tools continue. A protected
call is denied before dispatch when possible. An unchecked result becomes a
tool error if execution already started. The Bridge never retries the tool.
The controller handles recovery in the background. The next turn can adopt
a fresh policy in the same session. A release fault cannot replace the native
turn outcome.

Wrap the full asynchronous run in
`aw.runTask(sessionId, work, { cwd, signal })`. Start the protected input
inside `work` and await tool completion and session settlement before returning.
In a multi-turn bridge this includes `followup()`, `whenIdle()` and draining pending
children. The SDK admits one run per session and waits up to `attachTimeoutMs`
(default 5000 ms) for AW. Concurrent sessions have independent policy snapshots.
Calls from sessions without an active Task are denied. Child sessions with
distinct IDs need their own ownership binding. Cordis disposal closes the listener.

The cooperative profile covers text `input.submit`, `tool.before` and
`tool.after`. An application's own sanitizer can keep its ordinary `tools/post-execute`
listener. DSH first adopts that listener's content or value and runs its
content finalizer. AW checks the materialized result before `tools/result`,
Session history and model delivery. This ordering also covers matched native
bash results on the rc.5 managed replacement path.

For a successful, non-nested foreground `bash` result, AW authorizes
`content[0].text` and `value.stdout.text` together when their text matches.
sec-core scans the entire result, including stderr, metadata and additional
contexts. Both fields receive the verified masked text. Configure
`tool.after` with `on_error: withhold_result` to deliver a fixed error if a
scan fails, a sensitive result has divergent fields, or strict verification
cannot finish. The error contains no original value, metadata or contexts.
AW checks the event and step tool selectors before sending a callback.
Events with no matching steps open no Service journal. If any step matches,
the Service records the full ordered event, including skipped steps.
A matching replacement failure returns a fixed tool error even under `report`.
The model can call another tool in the same turn. The tool may already have
performed its external action. Report-only observer failures preserve native
delivery.

## Single-use Bash approvals

The `deepseek-cordis-approvals` profile covers top-level agent-loop `bash`
on DSH 0.2.1-rc.5. The application installs the Bridge alongside the native
`approval`, `workingDirectory` and preloaded `tools` services. Compile the
descriptor with this profile and use the same AW build for the Service and
SDK packages.

```bash
aw config descriptor --config "$AW_CONFIG" --agent dsh \
  --profile deepseek-cordis-approvals > "$AW_DESCRIPTOR"
```

Enable the native permission route and scope it to Bash. To let a Provider
pause a call independently, declare `ask` on its `tool.before` step, select
the same tool and use an operation that advertises that effect.

```yaml
permission.request:
  enabled: true
  required: true
  match: {tools: ["native:deepseek-harness:bash"]}
  approval_timeout_ms: 30000
  steps: []
```

Pass `onApprovalRequested` to `createDeepSeekBridge`. The callback receives
both event types and returns `allow_once`, `reject_once` or `cancelled`.
Display the tool, effective cwd, reason, any requested permissions and the
complete `toolCall.rawInputJson` to the authorized user. Dismiss the prompt
when the callback signal aborts. A native denial still vetoes an AW grant.

For direct Cordis presentation, install the plugin and wrap the turn with
`runTask` as above. The verified headless host disables the one-shot
`headless-runner` and lets the application drive its sessions.
For ACP presentation, pass a dedicated, unconnected
`@agentclientprotocol/sdk` 1.4.0 `ClientApp` as well. Install the companion
in the **same process** as this client and the DSH ACP plugin, then connect
the client to that plugin before attaching AW. The Bridge installs the
client's `session/request_permission` handler and maps the reply to the
original single-use option ID. An uncorrelated request receives cancellation.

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

The companion reads the original JSON string from the committed `tool/call`
event. It checks every value against the frozen execution, obtains the
native working directory, and carries the native approval reason when DSH
asks. The presenter receives the original whitespace, Unicode keys and
fractional `timeoutMs` such as `1000.5`. DSH rounds `9007199254740993` to
`9007199254740992` before pre-execute. The companion refuses that call before
presentation or execution. It also refuses any JSON object with repeated keys,
including names that match after decoding Unicode escapes. Missing call evidence or an unverified directory
also blocks the selected call. The preload checks the resolved shell directory
again before Bash launches or starts a job. Descriptor compilation and live
admission require the permission event and each approval step to select only Bash.

Stock ACP sends only the call ID in the permission request and a parsed
input in the preceding tool update. It lacks the original argument text.
Unattended managed headless and the ordinary Cordis descriptor reject required
approval policies at admission. DSH freezes the proposed arguments and retains
its native execution path throughout approval.

## Coverage

With `security.violation` enabled, the Adapter checks the published DSH
0.2.1-rc.5 Agent-loop build and stops startup on a mismatch. AW does not gate
ordinary entrypoints by version or profile name. Web, SDK, ACP, and custom
profiles have plugin-readiness checks; verify their actual input, tool, and
final-delivery behavior through [native acceptance](../validation.md).

The final check covers the verified headless top-level model, Session, and CLI
delivery. Nested/PTC results and direct `ToolRuntime.execute` consumers do not
cross this commit point; same-process `tools/result` observers see the tool.after result
before this independent security check. DSH's `skill` tool exposes only its name to the Hook,
so `check_skill` cannot receive a resolved Skill object and fails admission.

## Observe an application-owned ACP session closing

For DeepSeek Harness 0.2.1-rc.5 with ACP SDK 1.4.0, an application that owns the ACP client can observe an acknowledged session close. Configure an AW `sdk` target with a `session.end` step using `observe` and `on_error: report`. Use an AW CLI/Service, `@anolisa/aw-sdk` and DeepSeek SDK built together with session activation epoch support, or install a coordinated release containing that support. Earlier 0.2.2 builds of the core SDK silently ignore `sessionEpoch`. Connect a TypeScript `LanguageSource` to the target and keep its `SourceSession` open through the close.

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

Keep one ACP connection responsible for the native session and use each activation’s handle to close it. The pinned server rejects resume for an active ID. If two resumes race after a close on that connection, one acquires the activation and the other receives an ACP error. Concurrent calls and later calls to the same handle share its native close result. A successful resume retains the native ID and assigns a fresh AW epoch. A rejected close propagates the ACP error and emits no observation. The helper reports observation failures after successful native close. The managed headless, ACP launcher and Cordis tool profiles retain their existing Hook sets.
