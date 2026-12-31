# Codex CLI

[中文版](../../../zh/aw/agents/codex.md)

Use this guide to run local Codex CLI (`0.163.0` and `0.166.0` verified
baselines) under AW with `UserPromptSubmit`, `PreToolUse`, and `PostToolUse`
command Hooks, a local Responses gateway, or single-use approvals. Codex keeps
its model settings and native permissions; AW runs configured Provider steps in
order inside one command Hook per event.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed TUI / `exec` / plain stdio `app-server` | `aw connect` + `aw run --agent codex` | Prompt, tool-before, tool-after (`replace_result`), `compact.before` (`exec` and stdio `app-server`); max 1,024 correlations per `aw run` |
| Local Responses Gateway (`0.166.0`) | `aw run` + `@anolisa/aw-sdk/codex-gateway` | Guarded stdio `app-server` with loopback Responses redactor and pre-reviewed Hook trust |
| Cooperative worker (`0.166.0`) | `@anolisa/aw-sdk/codex-worker` + `aw connect --sdk-pid` | Late attach after `initialize`; optional `codex-gateway-approvals` for `exec_command` and `apply_patch` |

## Quickstart with `sec-core`

Prerequisites:

- Install Codex, sign in, and install `jq`.
- Copy the
  [sec-core example](../../../../../src/aw/crates/aw-service/examples/aw.codex-security.yaml)
  to `aw.yaml`, replace paths to Codex, the `sec-core` Provider and CLI, and the
  running `sec-core` socket.

1. On Codex `0.166.0`, output replacement or withholding requires a static
   direct-tool model catalog. Run this command using the same Codex executable
   configured in `aw.yaml`:

```bash
catalog="${CODEX_HOME:-$HOME/.codex}/aw-direct-models.json"
codex debug models --bundled |
  jq -e '.models |= map(select((.tool_mode // "direct") == "direct")) | select(.models | length > 0)' > "$catalog" &&
  jq -nr --arg path "$(realpath "$catalog")" '"model_catalog_json = " + ($path | @json)'
```

2. Add the printed `model_catalog_json` line to the top level of
   `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`) before the first
   table, and set both `code_mode = false` and `code_mode_only = false` under
   `[features]`.
3. From the directory containing `aw.yaml`, validate, install Hooks, review and
   trust the three AW commands inside Codex, then launch through `aw run`:

```bash
aw config validate --config aw.yaml
aw connect --config aw.yaml --agent codex
codex
# In Codex, run /hooks and trust the three exact AW command definitions; then exit.
aw run --config aw.yaml --agent codex
aw service status --config aw.yaml
aw service stop --config aw.yaml
```

4. Verify that `aw config validate` prints `configuration valid` and `aw run`
   starts after confirming Hook inventory and trust.

### Managed Hook installation, limits, and behavior

- **Hook backup reconciliation**: `aw connect` writes to
  `CODEX_HOME/hooks.json` (preserving existing Hooks without granting trust) and
  saves the displaced file as `hooks.json.aw-backup`. Before any reinstall or
  retry, stop native Hook editors, reconcile edits between `hooks.json` and
  `hooks.json.aw-backup`, move the backup out of that reserved path, rerun
  `aw connect`, and review trust in Codex. Direct Codex launches leave AW
  commands dormant; reinstall and re-trust if the `aw` binary path changes.
- **Admitted launch forms**: Only local TUI, `codex exec`, and local
  `codex app-server` stdio (`app-server` or `--listen stdio://`) are admitted.
  Other entrypoints, remote listeners, and unknown flags/overrides are rejected.
  Place command-line prompts after Codex's `--` delimiter (for example
  `aw run --config aw.yaml --agent codex -- -- "Check this project"`); options
  like `--ephemeral` go before `--`.
- **Context compaction (`compact.before`)**: On `0.163.0` and `0.166.0`, managed
  `exec` and local stdio `app-server` support `compact.before` (`best_effort` or
  `effects: [observe]` + `on_error: report`). Rerun `aw connect` and trust the
  added `PreCompact` command. Observers receive session, turn, operation ID, and
  trigger only (no transcript content or paths); compaction continues on failure.
  TUI and gateway workers do not advertise this event.
- **Plain stdio `app-server` and 1,024-correlation cap**: Set `argv` to
  `[/absolute/path/to/codex, app-server]` and spawn `aw run` as the client's
  stdio child. AW disables remote control via Codex's marker (`0.166.0`). Each
  `aw run` retains at most **1,024 cumulative event correlations** across all
  threads (each tool before+after uses 2 entries; prompt checks share the pool).
  Exhaustion reports `native_event_limit` (`block` denies, `withhold_result`
  withholds, `report` continues). Rotate workers between tasks by closing the
  stdio child, waiting for `aw run` to exit, and launching a fresh `aw run`
  (shared Service stays up). Plain stdio passes RPCs through, so clients must
  keep `cwd` and `config.toml` unchanged and avoid `thread/start.config`
  overrides; resume, fork, and config writes require a controlled RPC boundary.
- **Security and output replacement**: When `tool.before` is `required`, AW
  rejects other native `PreToolUse` Hooks at launch so peer Hooks cannot rewrite
  arguments after AW inspects them (without `required`, AW attests only to
  original input). Verified `scan_tool_output` (`pii.output_mode: replace_result`)
  replaces detected PII in ordinary model text with a fixed message.
  A failed replacement returns `AW result withheld` under `withhold_result`
  or under `report` without `best_effort`. With `withhold_result`, AW also
  withholds a matching result that lacks a supported text projection.
  A later step cannot release a withheld result. If the final step skips
  the tool, Codex still receives the last checked replacement.
  `PostToolUse` accepts up to 4 MiB to identify
  unselected tools (passed through); selected results keep the 1 MiB limit;
  unidentified results or callbacks over 4 MiB are withheld. Admission rejects
  Code Mode and peer `PostToolUse` Hooks when replacement is active. Replacement
  does not protect Code Mode, failures without `PostToolUse`, prior capture,
  telemetry, terminal streaming, or failed native Hook commands. See the
  [capability matrix](../../../../user-guide/en/aw/capabilities.md) and
  [native matrix](../../../../../src/aw/tests/native-matrix.json).

## Local Responses Gateway for Codex 0.166.0

Use the AW binary and TypeScript SDK built from the same revision. Set your AW
target `argv` to pin the provider selector so missing gateway arguments fail at
startup:

```yaml
argv: [/absolute/path/to/codex, app-server, --listen, "stdio://", -c, 'model_provider="gateway"']
```

1. Create a private `CODEX_HOME` and fixed canonical workspace `cwd`, configure
   approved sandbox, approval, shell, tool, and MCP settings in `config.toml`,
   and protect `CODEX_HOME`, workspace config layers, and the gateway from tool
   writes.
2. Review the AW command definitions on your deployment image and save their
   `hooks/list.currentHash` values keyed by `user_prompt_submit`, `pre_tool_use`,
   and `post_tool_use` (plus `session_start` / `stop` if enabled). On a fresh
   home where each AW handler is at group 0, handler 0, pass the `realpath`-resolved
   home to `reviewedHookTrust(home, pins)`, append it to `config.toml`, and run
   `aw connect --config aw.yaml --agent codex` (re-review pins whenever
   definitions change).
3. Start the authenticated loopback Responses gateway with
   `LOCAL_CODEX_GATEWAY_KEY`, remove any Bash MCP `PostToolUse` declaration from
   the controller thread config, and spawn AW from your client:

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

4. Inside the authenticated model gateway, wrap **both** direct Responses
   forwarding and Chat conversion (including retries) with
   `forwardCodexResponses`:

```js
return forwardCodexResponses(payload, text => redactor.text(text), (checked, counts) => {
  recordCredentialScan(counts);
  return forwardToConfiguredModel(checked);
});
```

Gateway contract rules:

- `gatewayArgs` pins provider ID (`[a-z][a-z0-9_-]{0,63}`, matching
  `model_provider`), nonempty display name (no quotes/control chars), loopback
  `http://127.0.0.1:PORT/v1`, bearer env var (`[A-Z][A-Z0-9_]{0,63}`, excluding
  `HOME`, `PATH`, and `LD_*`/`CODEX_*`/`AW_*`/`PYTHON*`/`NODE_*`), Responses
  wire protocol, and disabled WebSockets.
- The RPC relay accepts only `initialize`, `initialized`, `thread/start`,
  text-only `turn/start` (on threads created by this worker), and
  `turn/interrupt`. Resume, fork, dynamic tools, remote environments, Hook
  injection, and config writes are rejected. Start a new worker if the workspace
  changes.
- `forwardCodexResponses` scrubs string tool results and `input_text` blocks
  (`scanned`/`changed` counts). `input_image` stops the send unless you pass
  `{ allowImageOutput: true }` (validates fields, base64, and PNG/JPEG/WebP
  signatures). Optional `id` and `call_id` must be strings; `status` must be
  `in_progress`, `completed`, or `incomplete`. Remote URLs, file refs, unknown
  parts/fields, indirect conversations, and scrubber errors reject the send. AW
  Providers see raw output before gateway scrubbing; protect any consumer of
  shell `aggregatedOutput`, MCP `item/completed.result`, transcripts, or
  notifications separately. A peer credential `PreToolUse` is rejected when AW
  input checks are `required`.

### Check Responses before dispatch

Use `createCodexResponsesSender` for a gateway that controls every direct
Responses POST. The default CLI and gateway worker profiles do not provide
this check. Configure a separate [SDK model policy](../deployment/native-sdk.md#check-each-model-send)
with `availability: "required"`. Bind the SDK session ID to the authenticated
Codex thread ID. Reject requests without a trusted thread and task binding.

Create one sender before the retry loop. Supply the native `turnId` only when
known. Pass the final model and explicit input in `payload`. Use the selected
Responses URL and the current cancellation signal for the transport.

```js
import { createCodexResponsesSender } from "@anolisa/aw-sdk/codex-gateway";

const send = createCodexResponsesSender(session, { turnId, signal });
const attempt = (payload, url, threadId) => send(
  payload, text => redactor.text(text),
  body => fetch(url, {
    method: "POST", headers: { "Content-Type": "application/json" },
    body, redirect: "error", signal,
  }),
  { threadId },
);
```

Call `attempt` for each retry or fallback. Create a new sender for a tool
continuation. The sender runs the existing credential filter, serializes the
result once and calls `beforeModelRequest` with `api: "responses"`. Only a
checked `continue` releases the same UTF-8 string. A filter or check failure
stops this sender. An explicit policy denial raises `SourceDenied` from
`@anolisa/aw-sdk/sources` and stops the sender. Disable automatic retries and protocol conversion in the
transport. Direct CLI connections and other upstream routes remain outside
this check.

## Attach after app-server initialization

Use a dedicated Node process with the same private `CODEX_HOME`, reviewed Hook
definitions (always review both tool Hooks even for lifecycle-only policies,
plus `SessionStart`/`Stop` if enabled), fixed target `argv`, and authenticated
Responses gateway.

1. Compile the `codex-gateway-hooks` Descriptor in an application-owned
   directory:

```sh
umask 077
aw config descriptor --config "$PWD/aw.yaml" --agent codex --profile codex-gateway-hooks > deployment.json
```

2. In `CODEX_HOME/config.toml`, set `[shell_environment_policy]` with
   `inherit = "none"`, keep shell profile loading off, and omit `AW_CODEX_*` from
   `set` so shell commands cannot read Hook credentials. If your policy replaces
   or withholds results, keep both Code Mode flags off and provide a direct
   model catalog via `modelCatalogFile` (observation with `on_error: report`
   needs no catalog).
3. Start the cooperative worker and connect your app-server client to its
   `stdin`/`stdout`:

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

4. Send `initialize` and `initialized` (works before AW starts), then attach
   using the **Node process PID** (start external Services first if not using
   `on_demand`):

```sh
aw connect --config aw.yaml --sdk-pid "$WORKER_PID"
```

5. Record the returned `application_id` for idle disconnect:

```sh
aw disconnect --config aw.yaml --sdk-instance "$APPLICATION_ID"
```

Cooperative worker rules:

- **Task ownership and rotation**: An attached thread holds its Task from
  `thread/start` through the first `turn/completed` (a thread parked before its
  first turn keeps `aw disconnect` busy). Start a new thread after a policy
  revision changes, and rotate the worker after **1,024 threads** (each turn
  gets its own event budget released with its Scope). Close client `stdin` or
  await `worker.close()` to reap `app-server`.
- **Large frames and disconnect safety**: `PreToolUse` accepts up to 4 MiB to
  identify tools (unselected tools in an admitted turn can pass even over 1 MiB
  or with lossy JS numbers; selected checks/approvals require exact arguments
  `<= 1 MiB`; frames `> 4 MiB` or unknown identities fail locally). After
  disconnect, a worker with a verified direct catalog and exclusive trusted
  `PreToolUse` can keep conversing: unpolicyed turns deny tools; admitted turns
  keep their selectors (result-only rules withhold unchecked results when
  exclusive `PostToolUse` is verified; required before/input/approval checks
  still enforce). Reconnect and start a new turn to recover; AW never retries a
  tool.

## Single-use tool approvals

The `codex-gateway-approvals` profile covers `exec_command` and freeform
`apply_patch` on the `0.166.0` cooperative stdio worker when the authenticated
Responses gateway and worker run in the same process. TUI, `exec`, and
standalone `app-server` clients keep native approvals.

1. In `aw.yaml`, configure `permission.request` for native prompts and/or a
   `tool.before` Provider with `effects: [ask]` (set `approval_timeout_ms` on
   each event; a policy prompt and a later native prompt each require their own
   decision), then validate:

```sh
aw config validate --config aw.yaml
```

2. After finalizing `aw.yaml`, compile the read-only `0400` Descriptor with
   `--profile codex-gateway-approvals`:

```sh
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config "$PWD/aw.yaml" --agent codex \
    --profile codex-gateway-approvals > "$staged"
  install -m 0400 "$staged" deployment.json
)
```

3. Start the worker with that matched pair and pass `onApprovalRequested` to
   `startCodexWorker`, buffer complete model tool calls in your Responses
   handler, and publish only the item returned by `worker.gateToolCall` (discard
   on rejection; keep the outbound result scrubber):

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

Approval presenter contract:

- Display call ID, effective `cwd`, and verbatim `rawInputJson` (for Bash,
  original Responses `arguments` with whitespace; Providers read
  `tool.input.cmd`; for `apply_patch`, `{"command": patchText}`). Duplicate JSON
  keys (including Unicode escapes), unrepresentable numbers, expiry, unknown
  calls, and unsupported scopes stop the call.
- Admitted Bash arguments: `cmd`, optional `workdir` equal to workspace, integer
  `yield_time_ms` and `max_output_tokens`, `justification`, and
  `sandbox_permissions` (`use_default` or `require_escalated`). Command
  approvals also verify the native shell invocation in
  `toolCall.requestedPermissions.commandExecution` (max 512 characters).
- Return `allow_once`, `reject_once`, or `cancelled` (mapped to native `accept`,
  `decline`, `cancel`). Native denials still apply; `post_permission` is `false`.
