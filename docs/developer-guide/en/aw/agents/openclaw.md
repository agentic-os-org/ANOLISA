# OpenClaw

[中文版](../../../zh/aw/agents/openclaw.md)

Use this guide to run OpenClaw `2026.9.6` (verified baseline) under AW with
managed foreground launch, startup-bridge reloadable updates, or application-owned
`exec` single-use approvals. Run source examples from `src/aw` after building AW
with the [integration tutorial](../integration.md).

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed foreground Gateway | `aw run --agent openclaw` | `input.submit`, `tool.before`, `tool.after` (`replace_result`), `compact.before`, experimental `security.violation` |
| Native startup + idle policy updates | `aw instance setup` + `aw update` | Fixed per-run policy between `before_agent_run` and `agent_end`; add/remove tool steps while idle |
| Application-owned Gateway `exec` approval | `@anolisa/aw-sdk-openclaw` (`openclaw-exec-approvals`) | Interactive single-use `ask` approval on `native:openclaw:exec` |

### Context compaction (`compact.before`)

With fixed policy on the verified `2026.9.6` Gateway, `compact.before` observes
direct embedded-client compaction after the client selects the first nonempty
history or turn prefix and before summary extensions run.

- Thinking retries and model fallbacks reuse the same request, so observers run
  once; separate requests in the same session get distinct IDs.
- Manual requests report `manual`. Budget, overflow, and timeout recovery report
  `automatic` and include the original run ID as `turn_id` when available
  (`turn_id` is omitted for `manual`, missing run IDs, and `unknown`).
- The client waits within the event budget and sends metadata only. Empty
  selections, server-side compaction, native CLI backends, and reloadable policy
  are outside this boundary. The Gateway's earlier `before_compaction`
  notification alone does not confirm that any history was selected.

## User submission

On the verified OpenClaw `2026.9.6` foreground Gateway, configure `input.submit`
with a boolean Hook or Provider to observe or block text passed to
`before_agent_run`.

- AW checks native user triggers and binds the prompt to its session and run
  before model dispatch.
- A fallback model reuses the decision for identical text (including the pinned
  runtime's standard retry prefix); any other text change blocks the retry.
- Scheduled and heartbeat runs bypass `input.submit`. A blocked run returns the
  Gateway's native error.
- Only the AW plugin receives conversation access in the private overlay, and it
  forwards only the prompt and identities. History, system prompts, attachments,
  and routes outside this callback are excluded. Reloadable mode rejects
  `input.submit`.

## Start OpenClaw

Prerequisites:

- Install OpenClaw separately (`2026.9.6` is verified; other releases record
  their version and still require native plugin registration and Gateway
  readiness).
- Prepare an existing native JSON config file and an existing absolute state
  directory. If `openclaw` is not on `PATH`, set `argv` to its absolute path.
- Ensure no conflicting Gateway owns that state directory (AW refuses ownership
  conflicts and does not attach to a running Gateway). Custom wrappers must
  `exec` the Gateway because AW disables Node compile caching to keep readiness
  PID stable.

1. Run the [neutral OpenClaw example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.openclaw.yaml)
   from `src/aw`:

```bash
target/debug/aw run --config crates/aw-service/examples/aw.openclaw.yaml --agent openclaw \
  --native-settings /absolute/openclaw.json --native-state-dir /absolute/openclaw-state
```

2. Verify that AW reports native Hooks ready after the Gateway startup callback
   (reported separately from Service availability).

Runtime rules:

- AW writes a private configuration overlay and preserves existing
  authentication and sessions in the state directory.
- Each AW step becomes one native plugin handler: OpenClaw runs before handlers
  serially by priority and after handlers concurrently while keeping other
  plugins' priorities.
- Event budgets must stay within `1..12,000 ms`. Blocked attempts can still emit
  after callbacks with an error, so an after callback does not prove execution
  succeeded.
- Supported coverage applies to Agent execution inside the owned Gateway;
  operator `tools.invoke` is not a complete before/after entrypoint.
- The neutral example installs no security policy; reuse the same
  `aw-provider/v1alpha2` policy across supported adapters while respecting
  framework-specific Hook dialects and event coverage.

## Tool result replacement

AW applies `tool.after` replacements through OpenClaw's tool-result middleware
for a plain string or a single text block. For `exec` (and its `bash` alias), AW
updates `details.aggregated` together with `content[0].text` when both strings
match exactly; if they differ, `details.aggregated` stays unchanged and remains
subject to the Provider's retained-field checks. Paired replacement is verified
on OpenClaw `2026.9.6` with Node `24.16.0` on the foreground Gateway.

## Final tool result checks

Experimental `security.violation` (`observe` and `block`) supports exact
OpenClaw `2026.9.5`, `2026.9.6`, and `2026.9.7` builds on Node `24.16.0`.

> [!IMPORTANT]
> Run the
> [native acceptance fixture](../../../../../src/aw/docs/design/en/js-final-gate-compatibility.md#admission-and-scope)
> against your installed package before deploying this gate.

Prerequisites:

- Use the owned foreground Gateway (`aw run`), set the primary model provider
  explicitly to `openai-completions`, omit model fallbacks, and set
  `on_error: block` on the policy.
- Native package files stay untouched; AW installs a private preload only when
  `security.violation` is configured.

Behavior and exclusions:

- AW fingerprints and instruments the stream resolver and admits only the native
  `boundary-aware:openai-completions` strategy (Provider stream overrides and
  custom session streams fail before dispatch).
- Transcript records without native tool identity (`bashExecution`, custom
  messages, branch/compaction summaries) stop projection before conversion.
- The check inspects serialized text after result middleware, context
  conversion, and payload hooks (`2026.9.7` also waits for native request
  encoding). Policy denial, error, timeout, or invalid identity withholds the
  tool text, and changes to other request fields stop the model request
  (already-executed tool side effects remain).
- Session teardown or request cancellation kills the active callback, skips
  later steps, and closes the interrupted final event explicitly.
- Unknown builds, other model APIs, reloadable policy, multimodal results, and
  nested or background delivery are excluded. Remove `security.violation` and
  restart the Gateway to restore standard Hook behavior.

## Prepare native startup and update policy

For the verified OpenClaw `2026.9.6` foreground Gateway, install the startup
bridge once in a dedicated directory and launch the Gateway from a dedicated
shell. Keep the same Gateway arguments in `aw.yaml` and your native command.

1. Generate the startup bootstrap files and export the returned variables into a
   dedicated shell, then start the Gateway:

```bash
aw instance setup --config /absolute/aw.yaml --agent openclaw \
  --directory /absolute/aw-openclaw-startup \
  --native-settings /absolute/openclaw.json \
  --native-state-dir /absolute/openclaw-state > openclaw-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
export NODE_OPTIONS="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["NODE_OPTIONS"])')"
openclaw gateway run
```

   The preload prepares the binding before startup and the plugin confirms
   readiness at `gateway_start`. The private overlay grants only the AW plugin
   conversation-hook access to reserve runs (it does not export conversation
   content) and leaves your native configuration intact.

2. From another terminal, apply policy changes while the Gateway is idle:

```bash
aw update --config /absolute/aw.yaml --agent openclaw
```

### Reloadable bridge rules and limits

- **Per-run policy lock**: Policy stays fixed from `before_agent_run` through
  tool callbacks and successful `agent_end`. Both tool events support adding or
  removing steps between runs (including starting from an empty policy). Tool
  calls without an admitted run are blocked; `tools.invoke` remains outside this
  entrypoint.
- **Busy update gate**: Missing completion, native cancellation, duplicate
  active run IDs, or uncertain cleanup keep updates busy; restart the Gateway
  before resuming management.
- **4,096-run binding cap**: The bridge retains completed run IDs to reject
  delayed callbacks and ID reuse, up to 4,096 total distinct runs (active plus
  completed). Once reached, new runs are blocked until you restart the Gateway.
- **Execution order and budgets**: Before steps run sequentially; ordinary after
  observers run concurrently; a final replacement step runs after preceding
  observations. Denied tools' native completions are still audited. Event
  budgets stay `<= 12,000 ms`.
- **Teardown**: Exit the Gateway and dedicated shell, then remove the files
  listed by `aw instance setup` from the startup directory. Existing Gateways
  must restart before setup takes effect.

## Single-use approval for Gateway exec

An application owning a foreground OpenClaw `2026.9.6` Gateway on Linux (Node
`24.16.0`, pinned npm install, native OpenAI Completions transport, local
Gateway exec host) can enable `openclaw-exec-approvals` so a `tool.before`
Provider can return `ask` for `native:openclaw:exec`. Accepted model arguments
are `command`, optional `workdir`, and optional `timeoutSeconds`.

Prerequisites:

- Install matching `@anolisa/aw-sdk` and `@anolisa/aw-sdk-openclaw` packages.
- Configure `aw.yaml` with an absolute Service endpoint or state directory,
  `tool.before` scoped to `match.tools: ["native:openclaw:exec"]`,
  `approval_timeout_ms`, a Provider declaring `ask`, and `on_error: block` on
  every step. Match the `aw.yaml` agent command to the exact Node binary, native
  entry, and Gateway arguments.

1. Start AW Service with the private state directory configured in `aw.yaml`:

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

2. Print the approval plugin directory, add it to OpenClaw's
   `plugins.load.paths`, add `aw-native-hooks` to `plugins.allow`, and enable
   that plugin entry (use only one `aw-native-hooks` installation per Gateway):

```sh
node --input-type=module -e 'import {openClawApprovalPluginDirectory as dir} from "@anolisa/aw-sdk-openclaw"; console.log(dir)'
```

3. Create an application preload (for example `approval-app.mjs`). Your
   `showApprovalDialog` callback must display the session, tool name, native
   call ID, absolute execution directory, and verbatim
   `request.toolCall.rawInputJson`, return `allow_once`, `reject_once`, or
   `cancelled`, and close the prompt if the signal aborts:

```js
import { installOpenClawExecApprovals } from "@anolisa/aw-sdk-openclaw";
import { showApprovalDialog } from "./approval-ui.mjs";

await installOpenClawExecApprovals({
  configFile: "/absolute/aw.yaml",
  onApprovalRequested: showApprovalDialog,
});
```

4. Launch the application-owned Gateway with the preload before importing
   OpenClaw:

```sh
OPENCLAW_NO_RESPAWN=1 NODE_DISABLE_COMPILE_CACHE=1 \
  node --import /absolute/approval-app.mjs /absolute/node_modules/openclaw/openclaw.mjs gateway run
```

### Approval binding and disable steps

- **Verified execution binding**: Before displaying the prompt, the Gateway
  binds the native call object to its verbatim argument text and resolved
  working directory (unknown builds, unverified directories, and numeric values
  lost in JS parsing stop the call). After native hooks and parameter
  finalization, the executor consumes the single-use decision and re-verifies
  arguments and directory. At launch (including after deferred host approval),
  both the Linux launcher and IPC spawn broker verify directory path, device,
  and inode and start the child through the checked directory descriptor in
  procfs. Gateway modes requiring a separate service-child relay reject the
  call.
- **Native policy coexistence**: Native plugin vetoes, `requireApproval`, host
  exec policy, and `exec.approval.resolve` denials still block execution even
  after AW allows a call. Because native approval RPCs omit verbatim model
  inputs, this profile exposes no `permission.request` route and declares
  `post_permission: false`. The normal Gateway profile, `tools.invoke`, and
  unattended `aw run` have no presenter for this route.
- **Disable**: Stop the Gateway, remove the approval preload and its plugin
  entry, and restart with your previous native configuration.
