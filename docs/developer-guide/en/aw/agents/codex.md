# Codex CLI

[中文版](../../../zh/aw/agents/codex.md)

AW launches local Codex CLI through `aw run` and connects its
`UserPromptSubmit`, `PreToolUse` and `PostToolUse` command Hooks. Codex keeps its
model settings and native permissions. AW evaluates configured
Provider steps in order within one command Hook per event.

Use the [sec-core example](../../../../../src/aw/crates/aw-service/examples/aw.codex-security.yaml)
as one `aw.yaml` for prompt, tool-input and tool-output checks. Set the absolute
paths to Codex, the sec-core Provider and CLI, and the running sec-core socket.
Install Codex and sign in. On Codex 0.166.0, the example's output policy
requires a static catalog of direct-tool models. Use the same Codex executable
as in `aw.yaml` and run this command with `jq` installed.

```bash
catalog="${CODEX_HOME:-$HOME/.codex}/aw-direct-models.json"
codex debug models --bundled |
  jq -e '.models |= map(select((.tool_mode // "direct") == "direct")) | select(.models | length > 0)' > "$catalog" &&
  jq -nr --arg path "$(realpath "$catalog")" '"model_catalog_json = " + ($path | @json)'
```

Copy the printed `model_catalog_json` setting to the top level of
`$CODEX_HOME/config.toml` (default `~/.codex/config.toml`), before the first
table. Update the existing setting if present. Set both `code_mode` and
`code_mode_only` to `false` in the `[features]` table. Then run the
following commands from the directory containing `aw.yaml`.

```bash
aw config validate --config aw.yaml
aw connect --config aw.yaml --agent codex
codex
# In Codex, run /hooks and trust the three exact AW command definitions; then exit.
aw run --config aw.yaml --agent codex
aw service status --config aw.yaml
aw service stop --config aw.yaml
```

`aw connect` adds stable definitions to `CODEX_HOME/hooks.json` (or
`~/.codex/hooks.json`) and preserves existing Hooks. It does not grant trust.
`aw run` records the reported Codex version and checks the enabled Hook inventory, trust, and the selected
AW policy before starting a session. A direct Codex launch leaves the installed
AW commands dormant. Reinstall and review trust if the AW executable path changes.

AW serializes its installers within one Codex home. When updating an existing
Hooks file, it retains the displaced file as `hooks.json.aw-backup`, including
late writes through an editor's open file descriptor. Every reinstall, including
an unchanged retry after interruption or a successful install, requires this
backup to be reconciled first. Stop native Hook editors, review the live file and
the backup, merge any user edits, then move the backup outside this reserved path.
Rerun installation and review native trust after editing Hook definitions.
Cancellation observed before publication leaves the live Hooks unchanged; once
publication commits, AW completes its sync and recovery checks.

On Codex 0.163.0 and 0.166.0, managed `exec` and local stdio `app-server`
can observe `compact.before`. Select a Provider's `best_effort` compaction
observer or configure `effects: [observe]` with `on_error: report`. Rerun
`aw connect` and trust the additional `PreCompact` command. Codex waits
for the command within its budget before generating a summary. Observers
receive the session, turn, operation ID and trigger without transcript
contents or paths. Compaction continues on observer failure. The TUI and
gateway workers do not advertise this event.

For a business client using local app-server stdio, set `spec.agents.codex.argv` to
`[/absolute/path/to/codex, app-server]`. Have the client spawn
`aw run --config aw.yaml --agent codex` as its stdio child. The same AW Provider
steps apply to new threads using
the launch directory and native Codex configuration. This path passed native
prompt denial, tool denial and ordinary model-text replacement on 0.163.0 and
0.166.0. `aw run` admits only local stdio (`app-server` or
`--listen stdio://`), for a trusted fixed-config client. The guarded gateway launch below accepts a fixed set of model settings. AW sets Codex's
remote-control disabled marker for both the inventory probe and the launched
app-server. Codex 0.166.0 consumes this marker before resolving persisted
remote-control state; the launched server reports remote control disabled.

Each managed `aw run` instance retains at most 1024 cumulative event correlations,
including closed events. A tool's before and after Hooks consume two entries;
prompt Hooks share this capacity, so prompt checks reduce the 512-tool-pair upper
bound. Starting another Codex thread in the same app-server does not reset it.
At exhaustion, AW reports `native_event_limit`; `on_error: block` rejects further
prompt/tool operations and `withhold_result` withholds further results. A `report`
step continues according to its configured failure policy. Plan worker rotation
between completed tasks before the limit: close the stdio child, wait for `aw run`
to exit, then launch a new `aw run` instance. This releases the old correlations
and restores capacity while allowing the shared AW service to remain running.

On the plain stdio path the client must keep thread and turn cwd and configuration unchanged.
Codex accepts `thread/start.config` overrides that can disable Hooks.
AW passes plain stdio RPCs through to Codex. Use this path with a trusted client
that creates new threads under the launch configuration. If the worker syncs
`config.toml` between turns, keep Hooks enabled and the AW definitions intact.
Thread resume, fork, cwd/config overrides and configuration writes require a controlled RPC boundary
before they can carry the same security claim.

The example checks user text for prompt injection and PII before model dispatch.
For Bash tools, sec-core checks code and input PII before execution. The example
blocks unmapped tools until their native input fields are mapped and verified.
When `tool.before` is required, AW rejects other native PreToolUse Hooks at
launch. Codex can execute arguments rewritten by another Hook after AW checks
the original input. Without `required`, retained PreToolUse Hooks may rewrite
the executed arguments; AW attests only to the original input.
PostToolUse records completion. Codex 0.163.0 and 0.166.0 have been verified
with the example's final `scan_tool_output` step, which returns `replace_result`
for detected output PII in ordinary model-visible text. A failed replacement
returns `AW result withheld` under both `report` and `withhold_result`. The model
can continue without retrying the completed tool. The latter setting also
withholds a selected result without a supported text projection.
PostToolUse accepts up to 4 MiB to identify results outside `match.tools`.
These results pass through without calling that Provider. The 1 MiB event
limit still applies to selected results. If AW cannot establish the result's
identity or the native callback exceeds 4 MiB, the bound Hook withholds it.
Admission rejects Code Mode and
other PostToolUse Hooks for this configuration. The example sets
`pii.output_mode: replace_result`; sec-core
uses one fixed withheld message for detected PII rather than a fieldwise edit.

This Hook behavior marks the native Hook as stopped. The reported CLI version
is recorded at launch. The fixed-thread gateway also requires 0.166.0. The replacement does not protect Code Mode, tool failures
without PostToolUse, prior result capture,
telemetry, terminal streaming, or a failed native Hook command. MCP structured
results become replacement text in the ordinary model request. Keep output PII
controls in the native tool or another enforcing boundary when full delivery
protection is required.

The admitted launch forms are a new local TUI, `codex exec` and local
`codex app-server` stdio. AW rejects other CLI entrypoints, remote listeners,
unrecognized startup configuration overrides and unknown arguments because they can change
the checked Hook inventory or session boundary. Put a command-line prompt after
Codex's `--` delimiter so it cannot be interpreted as a hidden or future subcommand.
For a TUI target use `aw run --config aw.yaml --agent codex -- -- "Check this project"`;
for an exec target use `argv: [/absolute/path/to/codex, exec]` and the same prompt
delimiter. Options such as `--ephemeral` go before Codex's delimiter. Native
Hooks may run concurrently with the AW Hook when `tool.before` is not required.
The native CLI's own permission
decision still applies. The [capability matrix](../../../../user-guide/en/aw/capabilities.md)
lists admitted effects; the [native matrix](../../../../../src/aw/tests/native-matrix.json)
records the local model acceptance scope.

## Local Responses Gateway for Codex 0.166.0

Use the AW binary and TypeScript SDK built from this revision. The guarded
launch binds one local stdio worker before its first thread. Set its
AW target to the following argv. Keeping the provider selector in the deployment
configuration makes an omitted gateway argument fail at startup.

```yaml
argv: [/absolute/path/to/codex, app-server, --listen, "stdio://", -c, 'model_provider="gateway"']
```

1. Create a private `CODEX_HOME` and choose the canonical workspace cwd before
   prewarming. Keep both fixed for the worker. Put deployment-approved sandbox,
   approval, shell environment, tool and MCP settings in its native `config.toml`.
   Protect the home, workspace configuration layers and gateway from tool writes.
2. Review the three AW command definitions on the deployment image, including
   executable path, matcher, synchronous execution and timeout. Save their native
   `hooks/list.currentHash` values as trusted deployment inputs keyed by
   `user_prompt_submit`, `pre_tool_use` and `post_tool_use`. For a fresh home where
   each AW handler occupies group 0, handler 0, pass the canonical home path
   (using `realpath` when `CODEX_HOME` is reached through a symlink, since Codex
   looks up trust keys by the physical `hooks.json` path), append
   `reviewedHookTrust(home, pins)` to the generated TOML, and run
   `aw connect --config aw.yaml --agent codex` under that home. This skips
   separate native trust discovery for each worker.
   The launch probe still verifies the effective inventory, trust and cwd. Review
   new pins when definitions change. When enabling `SessionStart` or `Stop`, include the reviewed hash of each enabled Hook under `session_start` or `stop` in the same pins object.
3. Start the authenticated loopback Responses gateway and pass its key in
   `LOCAL_CODEX_GATEWAY_KEY`. Change the client's spawn site to start AW with
   the following arguments. Use the same home and cwd for installation and launch.

```js
import { spawn } from "node:child_process";
import {
  gatewayArgs, reviewedHookTrust, forwardCodexResponses,
} from "@anolisa/aw-sdk/codex-gateway";

const gateway = { provider: "gateway", name: "Local Gateway", envKey: "LOCAL_CODEX_GATEWAY_KEY" };
const child = spawn(aw, [
  "run", "--config", awConfig, "--agent", "codex", "--", ...gatewayArgs(port, gateway),
], { cwd, env, stdio: ["pipe", "pipe", "pipe"] });
```

The five appended `-c` pairs select the provider name, literal
`http://127.0.0.1:PORT/v1` endpoint, environment key, Responses wire protocol
and disabled WebSockets. Set `gateway.provider` to the same ID as
`model_provider` in the AW target. IDs match `[a-z][a-z0-9_-]{0,63}`.
Use a nonempty display name without quotes or control characters. The bearer
variable name must match `[A-Z][A-Z0-9_]{0,63}` and be dedicated to the gateway.
Reserved names include `HOME`, `PATH`, and names starting with `LD_`, `CODEX_`,
`AW_`, `PYTHON` or `NODE_`. AW checks the same arguments in the inventory process.
The RPC relay accepts `initialize`, `initialized`, `thread/start`, text-only
`turn/start` and `turn/interrupt`. Turns must use a thread ID returned by this
worker. A new thread can select the launch cwd, model, fixed provider, ephemeral
flag, developer instructions, context window and reasoning effort. The relay
rejects resume, fork, dynamic tools, remote environments, Hook injection, config
writes and other overrides. Use a new worker when the workspace changes.
`aw instance prepare` requires a native registration or SDK factory. For late attachment, start the cooperative worker described below.

Remove the Bash MCP PostToolUse declaration from the controller's thread
configuration. AW owns the native result decision. At the authenticated model
gateway, pass each parsed Responses body through the same live credential
redactor used when resolving secrets. Put **both** direct Responses forwarding
and Chat conversion, including retries, inside the callback.

```js
return forwardCodexResponses(payload, text => redactor.text(text), (checked, counts) => {
  recordCredentialScan(counts);
  return forwardToConfiguredModel(checked);
});
```

The gateway scrubs each string tool result and each `input_text` block in a
result array. `scanned` counts those strings and `changed` counts the ones the
scrubber modified. By default, an `input_image` block stops the entire send.
To allow inline images, pass `{ allowImageOutput: true }` as the fourth
argument. The gateway checks the fields, base64 encoding and PNG, JPEG or
WebP signature, then forwards the image bytes and embedded metadata unchanged.
Mixed arrays keep their order. For both result shapes, optional `id` and
`call_id` must be strings, and `status` must be `in_progress`, `completed`
or `incomplete` when present.
Remote image URLs, file references, unknown parts or fields in a result block,
indirect conversations and scrubber failures stop the entire send. Return an
error to Codex on rejection.
The AW Provider receives the original tool output before the gateway scrub.
The optional credential PreToolUse can be installed and reviewed at startup only
with a policy that permits native input rewriting. Required AW input checks reject
that peer. Shell `aggregatedOutput`, MCP `item/completed.result`, transcripts and
notification consumers can see original data before model egress. Protect each
consumer that stores or exports these fields.

## Attach after app-server initialization

Use a dedicated Node process with the same private `CODEX_HOME`, reviewed
definitions, fixed target argv and authenticated Responses gateway described
above. Compile the descriptor in an application-owned directory. Install and
review all configured command Hooks, including SessionStart and Stop when used.

```sh
umask 077
aw config descriptor --config aw.yaml --agent codex --profile codex-gateway-hooks > deployment.json
```

In `CODEX_HOME/config.toml`, set `[shell_environment_policy]` with
`inherit = "none"`. Leave shell profile loading off and keep `AW_CODEX_*`
out of the shell policy's `set` table. This keeps the reviewed callbacks'
environment out of native shell commands.

For Codex 0.166.0, a policy that can replace or withhold a result needs a
static native model catalog. Supply its path as `modelCatalogFile` to the
worker or set `model_catalog_json` in Codex configuration for managed launch.
Use a valid Codex catalog whose entries specify `tool_mode: "direct"` or
omit tool mode. AW pins a private copy for the child. Both Code Mode feature
flags must be off. Codex then resolves catalog matches and fallback models
to direct tools. Observation with `on_error: report` needs no catalog.

The application's worker entrypoint takes the absolute config and descriptor
paths, the installed AW and Codex executables, and the gateway's listening port.

```js
import { startCodexWorker } from "@anolisa/aw-sdk/codex-worker";

const worker = await startCodexWorker({
  configFile, descriptorFile, executable: codexPath, awExecutable: awPath,
  modelCatalogFile: directModelCatalogPath,
  port, gateway: { provider: "gateway", name: "Local Gateway", envKey: "LOCAL_GATEWAY_KEY" },
  attachTimeoutMs: 5000,
});
process.once("SIGTERM", () => { void worker.close(); });
await worker.done;
```

Connect the app-server client to this process's stdin and stdout. Send
`initialize` and `initialized`. Initialization returns the native version
before AW service startup. Run the following command with the **Node process
PID**. With on-demand startup the controller starts or reuses the configured
service. With an external service, start it before attaching.

```sh
aw connect --config aw.yaml --sdk-pid "$WORKER_PID"
```

A successful attach returns the application ID. The worker checks the workspace
inventory before thread creation and the loaded thread's inventory before
each turn. An attached thread holds its Task from `thread/start` until the first
`turn/completed`. A thread parked before its first turn keeps disconnect busy.
Complete a turn or close the worker to release it. Later turns open fresh Tasks.
Start a new thread after an AW policy revision changes.

The cooperative profile always installs tool-before and tool-after observation
routes. Managed launch adds these observations when target evidence is enabled.
Review both tool hooks for the worker even with a lifecycle-only policy.

```sh
aw disconnect --config aw.yaml --sdk-instance "$APPLICATION_ID"
```

The cooperative worker accepts PreToolUse frames up to 4 MiB to identify the tool.
An admitted turn can pass unrelated tools through even with arguments above
1 MiB or numbers outside JavaScript's exact range. Selected checks and approvals
still require exact arguments within 1 MiB. Larger frames or unknown tool
identities cause a local refusal.

After disconnect, a worker with a verified direct-tool catalog and an exclusive,
trusted PreToolUse handler can continue the conversation. A turn without an
admitted policy denies tool calls. If the Service disconnects during an admitted
turn, the worker keeps that turn's selectors. With verified exclusive PostToolUse
delivery, a result-only rule allows dispatch and withholds any unchecked result.
Required before checks and approvals still apply. Configured input checks reject
unchecked prompts. Without a verified veto the worker rejects admission.
Reconnect the worker and submit a new turn. AW never retries a tool. Close the client's stdin or await
`worker.close()` to reap the owned app-server. The worker accepts integer
request IDs and applies the same fixed-thread and model-egress constraints as
the managed gateway. Rotate it after 1024 threads. Each turn has its own
event budget, which is released with its Scope.

## Single-use tool approvals

The `codex-gateway-approvals` descriptor supports `exec_command` and freeform
`apply_patch` on the 0.166.0 cooperative stdio worker. Run the authenticated
Responses gateway and worker in the same application, with a fixed absolute
workspace, private Codex home, reviewed Hooks and a direct model catalog.
The verified entrypoint is the application-owned worker. TUI, exec and
standalone app-server clients retain their existing native approval handling.

Generate the descriptor with `--profile codex-gateway-approvals`. Configure
`permission.request` alone to present native prompts. The gateway validates the
arguments, then the native PreToolUse callback records the observation. Add a
`tool.before` Provider with `effects: [ask]` to prompt at the gateway as well. Set each event's `approval_timeout_ms`
to the maximum time the user has to reply. A policy prompt and a later native
prompt each require their own decision.

```js
const worker = await startCodexWorker({
  ...workerOptions,
  onApprovalRequested: (request, signal) => displaySingleUsePrompt(request, signal),
});

// In the authenticated Responses handler, buffer a complete model tool call.
// Use the metadata from this incoming Codex request, including for retries.
const { thread_id, turn_id } = request.client_metadata;
const checked = await worker.gateToolCall(thread_id, turn_id, completeItem);
await publishToolItem(checked);
```

The application supplies the presenter and the two gateway functions in this
example. Hold all executable items and argument deltas until the gate
returns. Publish only its returned item, once. On rejection, discard the
call and end the response or report the denial to the model. Apply the same
gate to every tool-bearing response path. Keep the existing result scrubber
on outbound requests to the model.

The presenter receives the call ID, effective cwd and `rawInputJson`.
For Bash this string contains the original Responses `arguments`, including
whitespace. The gateway rejects duplicate argument keys, including equivalent
Unicode escapes, before presenting or publishing the call. In this profile a Provider reads the command from `tool.input.cmd`.
The worker admits local `cmd`, optional `workdir` equal to the workspace,
integer `yield_time_ms` and `max_output_tokens`, `justification`, and
`sandbox_permissions` of `use_default` or `require_escalated`.
For a freeform patch the JSON input is Codex's `{"command": patchText}`
projection. A sole reviewed PreToolUse checks the command or patch text,
thread, turn, call ID and cwd. A file approval takes its directory from this
callback. A command approval also checks the native shell invocation and
supplies it in `toolCall.requestedPermissions.commandExecution`. The complete
rendered native invocation must fit the permission entry limit of 512 characters.

Return `allow_once`, `reject_once`, or `cancelled` from the presenter.
The corresponding native decisions are `accept`, `decline`, and `cancel`.
Expiry, unknown calls, unsupported permission scopes, or an unrepresentable
number close the gate. Native denials remain effective. The profile advertises
`post_permission: false`.
