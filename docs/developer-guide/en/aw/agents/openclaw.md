# OpenClaw

[中文版](../../../zh/aw/agents/openclaw.md)

Run source examples from `src/aw`; build AW with the [integration tutorial](../integration.md) first.

With fixed policy on the verified 2026.9.6 Gateway, `compact.before` covers direct embedded client compaction. AW observes the first nonempty history or turn prefix after selection and before the client's summary extensions. Thinking retries and model fallbacks reuse the same request, so observers run once. Separate requests in the same session receive distinct IDs. Manual requests report `manual`. Budget, overflow and timeout recovery report `automatic` and include the original run ID as `turn_id` when available. AW omits `turn_id` for manual requests, missing run IDs and unknown triggers (`unknown`).

The client waits for observers within the event budget. Only metadata is sent. Empty selections, server-side compaction, native CLI backends and reloadable policy are outside this boundary. The Gateway's earlier `before_compaction` notification alone does not establish that any history was selected.

## User submission

On the verified OpenClaw 2026.9.6 foreground Gateway, configure `input.submit` with a boolean Hook or Provider to observe or block the text supplied to `before_agent_run`. AW checks the native user trigger and binds the prompt to its session and run before model dispatch. A fallback model reuses the decision for identical text, including the pinned runtime’s standard retry prefix. A change to that text blocks the retry. Scheduled and heartbeat runs bypass the input check. A blocked run returns the Gateway's native error. Only the AW plugin receives conversation access in the private overlay; it forwards the prompt and identities. History, system prompts, attachments and routes outside this callback are outside the check. Reloadable mode rejects this event.

## Start OpenClaw

Install OpenClaw separately; 2026.9.6 is the verified baseline. AW records the
installed version and requires native plugin registration and Gateway readiness
for other releases. The example uses `argv: [openclaw, gateway, run]`;
set an absolute executable path if needed. Supply the existing native JSON
configuration and an existing absolute state directory. AW writes a private
configuration overlay and retains that directory's authentication and sessions.
It refuses conflicting Gateway ownership and does not attach to a running one.
AW disables Node compile caching for the owned Gateway to prevent launcher
respawns from changing its readiness PID; custom wrappers must exec the Gateway.

Each AW step becomes one native plugin handler. OpenClaw runs before handlers
serially by native priority and after handlers concurrently; other plugins retain
their priorities. Event budgets must be 1..12,000 ms. Blocked attempts can still
produce after callbacks with an error, so after does not imply successful execution.
The supported path is Agent execution inside the new Gateway; operator
`tools.invoke` is not a complete before/after entrypoint. AW reports native Hooks
ready after the Gateway startup callback, separately from service availability.

```bash
target/debug/aw run --config crates/aw-service/examples/aw.openclaw.yaml --agent openclaw \
  --native-settings /absolute/openclaw.json --native-state-dir /absolute/openclaw-state
```

The [neutral OpenClaw example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.openclaw.yaml)
runs commands before and after tools; it installs no security policy. Use the
same `aw-provider/v1alpha2` policy configuration across supported adapters.
The native Hook output dialect and event coverage remain framework-specific.

## Tool result replacement

AW applies `tool.after` replacements through OpenClaw's tool-result middleware.
It can replace a plain string or the text of a single text block. For `exec`
(including its `bash` alias), AW updates `details.aggregated` together with
`content[0].text` when the two strings match exactly. A different aggregate
stays in the result and remains subject to the Provider's retained-field checks.
Paired replacement was verified with OpenClaw 2026.9.6 and Node 24.16.0
on the foreground Gateway.

## Final tool result checks

The development implementation supports experimental `security.violation`
`observe` and `block` for exact OpenClaw 2026.9.5, 2026.9.6 and 2026.9.7 builds,
verified with Node 24.16.0. Use the owned foreground Gateway, explicitly configure
its primary model provider as `openai-completions`, and omit model fallbacks.
The policy must use `on_error: block`. Native package files remain unchanged;
the launcher installs a private preload only when the final event is configured.

The stream resolver is also fingerprinted and instrumented. Only the native
`boundary-aware:openai-completions` strategy is admitted; Provider stream
overrides and custom session streams are rejected before dispatch. Transcript
records without a native tool identity (`bashExecution`, custom messages,
branch and compaction summaries) stop projection before conversion. Session
teardown or request cancellation kills the active callback and skips later
steps; an interrupted final event is explicitly closed.

The final check uses the serialized text after result middleware, context
conversion and payload hooks; 2026.9.7 additionally waits for native request
encoding. Policy denial, error, timeout or invalid identity withholds the tool
text. Changes to other request fields stop the model request. Already completed
tool side effects remain. Unknown builds, other model APIs, reloadable policy,
multimodal results, nested and background delivery are outside this capability.
Run the [native acceptance fixture](../../../../../src/aw/docs/design/en/js-final-gate-compatibility.md#admission-and-scope)
against the actual installed package before deployment. Remove the final event
and restart the owned Gateway to return to ordinary Hook behavior.

## Prepare native startup and update policy

For the verified OpenClaw 2026.9.6 foreground Gateway, install the startup bridge
once in a dedicated directory. Use a dedicated shell for its environment, and
restart the Gateway once. Node must satisfy the installed OpenClaw release's
runtime requirements. Keep the same Gateway arguments in `aw.yaml` and in the
native command.

```bash
aw instance setup --config /absolute/aw.yaml --agent openclaw \
  --directory /absolute/aw-openclaw-startup \
  --native-settings /absolute/openclaw.json \
  --native-state-dir /absolute/openclaw-state > openclaw-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
export NODE_OPTIONS="$(python3 -c 'import json; print(json.load(open("openclaw-startup.json"))["environment"]["NODE_OPTIONS"])')"
openclaw gateway run
```

The preload prepares the binding before native startup; the plugin confirms
readiness at `gateway_start`. The private overlay grants only the AW plugin
conversation-hook access so it can reserve each native run. The bridge retains
session/run identities and policy metadata; it does not export the conversation
received by that lifecycle hook. The user's native configuration stays intact.

From another terminal, update an idle instance using the same configuration:

```bash
aw update --config /absolute/aw.yaml --agent openclaw
```

The policy stays fixed from `before_agent_run` through completed tool callbacks
and successful `agent_end`. Both tool events support adding or removing steps
between runs, including an initially empty policy. Missing completion, native
cancellation, duplicate active run identities and uncertain cleanup keep updates busy;
restart that Gateway before resuming management. Tool calls without admitted
runs are blocked. Native `tools.invoke` remains outside this managed entrypoint.

The bridge retains completed identities to reject delayed callbacks and run-ID
reuse. Each binding admits at most 4,096 distinct runs, including active and
completed runs. At that limit, new runs are blocked; restart the Gateway to
create a new binding before continuing.

The stable bridge executes before steps sequentially and ordinary after
observers concurrently. A replacement policy executes its final replacement
step after its preceding observations. Native completion after a denied tool is
still audited. Event budgets remain at most 12,000 ms.

To stop using this startup bridge, exit the Gateway and the dedicated shell,
then remove the files listed by `setup` from the selected startup directory.
A subsequent native launch uses the original configuration. Existing Gateway
processes need their own restart before this preparation takes effect.

## Single-use approval for Gateway exec

An application that owns a foreground OpenClaw 2026.9.6 Gateway can select
`openclaw-exec-approvals`. This profile supports a Provider returning `ask`
on `tool.before` for the native `exec` tool. Use the pinned npm installation
with the matching `@anolisa/aw-sdk` and `@anolisa/aw-sdk-openclaw` packages,
Node 24.16.0 on Linux, the native OpenAI Completions model transport and
the local Gateway exec host. The accepted model arguments are `command`, an
optional `workdir` and an optional `timeoutSeconds`.

1. Start the AW Service with `aw service serve --config /absolute/aw.yaml`.
   Set an absolute Service endpoint or state directory. Scope the enabled
   `tool.before` event to `match.tools: ["native:openclaw:exec"]`. Configure
   `approval_timeout_ms`, a Provider operation that declares the `ask` effect,
   and `on_error: block` for every step.
2. From the application, obtain the approval plugin's absolute directory with
   the following command. Put this path in the native `plugins.load.paths`,
   include `aw-native-hooks` in `plugins.allow`, and enable its entry.
   Use one installation of that plugin ID per Gateway.

   ```sh
   node --input-type=module -e 'import {openClawApprovalPluginDirectory as dir} from "@anolisa/aw-sdk-openclaw"; console.log(dir)'
   ```

3. Create an application preload such as `approval-app.mjs`. Supply a UI
   callback that displays the session, tool name, native call ID, absolute
   execution directory and verbatim `request.toolCall.rawInputJson`. Return
   the user's `allow_once`, `reject_once` or `cancelled` choice. Close the
   prompt when the signal aborts.

   ```js
   import { installOpenClawExecApprovals } from "@anolisa/aw-sdk-openclaw";
   import { showApprovalDialog } from "./approval-ui.mjs";

   await installOpenClawExecApprovals({
     configFile: "/absolute/aw.yaml",
     onApprovalRequested: showApprovalDialog,
   });
   ```

4. Start the application-owned Gateway with this preload before importing
   OpenClaw. Its `aw.yaml` agent command should identify the same Node binary,
   native entry and Gateway arguments.

   ```sh
   OPENCLAW_NO_RESPAWN=1 NODE_DISABLE_COMPILE_CACHE=1 \
     node --import /absolute/approval-app.mjs /absolute/node_modules/openclaw/openclaw.mjs gateway run
   ```

The Gateway binds the native call object to its original argument text and
resolved working directory before presentation. Unknown builds, unverified
directories and numeric values lost in JavaScript parsing stop the call.
After native hooks and parameter finalization, the executor consumes the
single-use decision and checks the arguments and directory again. At process launch, including after deferred host approval,
the Linux launcher opens the directory and checks its path, device and inode.
The spawn broker receives the same binding over IPC. Both launchers start the
child through the checked directory descriptor in procfs. Gateway modes that
require a separate service-child relay reject the call. Native
plugin vetoes, `requireApproval` and the host exec policy keep their own
decision. A denial from `exec.approval.resolve` after AW allows the call
still prevents host execution. Native approval RPCs carry a command or presentation summary that
lacks the model's verbatim inputs, so this profile exposes no
`permission.request` route and declares `post_permission: false`.

The normal Gateway profile, operator `tools.invoke` and unattended `aw run`
have no AW presenter for this route. To disable it, stop the Gateway, remove
the approval preload and its plugin entry, and restart with the previous native
configuration.
