# Pi SDK

[中文版](../../../zh/aw/agents/pi.md)

Run source examples from `src/aw`; build AW with the [integration tutorial](../integration.md) first.

Managed and SDK workers can observe `compact.before` when the installed extension runner dispatches `session_before_compact`. Manual, threshold and overflow callbacks each receive a fresh operation ID. Native extensions keep their cancellation and custom summary decisions. Use a fresh managed session when replacing the runner. Direct history edits and compaction entries returned by turn extensions bypass this callback. In a resident worker, manual compaction leaves the session open for the next prompt. With input checks enabled, AW verifies Pi’s native rendering of the summary and rejects altered user content. Calling `session.abort()` during compaction still cancels the task.

AW waits for observers within the event budget before calling native extensions. The default event contains metadata only. Set `include_compaction_context: true` on the authorized Provider binding to receive Pi's `messagesToSummarize` followed by `turnPrefixMessages` in `compaction_context.messages`. This snapshot excludes retained branch entries and the separate previous summary. Empty, non-serializable or oversized selections (over 4,096 messages or 256 KiB of encoded context) yield metadata only. A later cancellation can leave the original history unchanged.

## Start a Pi SDK worker

For a high-code Pi application, use `adapter: pi` with the public Coding Agent/Core
SDKs and Node.js >=22.19.0. The 24 published matching pairs from 0.84.2
through 1.5.2 passed public factory, input submission and strict output checks
with the package conditions below. AW checks package identity, module layout
and native Agent/AgentSession interfaces, and records the installed Coding Agent
version. AW owns a foreground SDK worker and connects both tool Hook points.
Install the packages in your application with a committed lockfile and retain
your model/auth settings.
The native Pi CLI is a separate entrypoint and is not launched by this adapter.

The published 0.85.0 Coding Agent imports `@earendil-works/pi-server` without
declaring it. Install `@earendil-works/pi-server@0.85.0` alongside the matching
Coding Agent/Core pair. For 1.0.1–1.1.0, lock `@earendil-works/chord`,
`pi-agent-core`, `pi-ai`, `pi-codemode`, `pi-mcp` and `pi-tui` to the same Pi
release; npm's unlocked transitive resolution can load an incompatible
`pi-codemode` and fail during SDK import. Run `npm ci` from that lockfile.

For 0.85.0, install the missing package with the pair:

```bash
npm install --save-exact @earendil-works/pi-coding-agent@0.85.0 \
  @earendil-works/pi-agent-core@0.85.0 @earendil-works/pi-server@0.85.0
```

For 1.0.1–1.1.0, select the release used by the application and lock its Pi
package family. This example uses 1.1.0:

```bash
PI_VERSION=1.1.0
npm install --save-exact \
  "@earendil-works/pi-coding-agent@$PI_VERSION" \
  "@earendil-works/pi-agent-core@$PI_VERSION" \
  "@earendil-works/pi-ai@$PI_VERSION" \
  "@earendil-works/pi-codemode@$PI_VERSION" \
  "@earendil-works/pi-mcp@$PI_VERSION" \
  "@earendil-works/pi-tui@$PI_VERSION" \
  "@earendil-works/chord@$PI_VERSION"
```

Expose your existing public factory and foreground task in an absolute `.mjs`
application module:

```javascript
export async function createSession({ sdk }) {
  return sdk.createAgentSession({
    cwd: process.cwd(),
    agentDir: "/absolute/existing-pi-agent-directory",
  });
}

export async function run(session, { args }) {
  await session.prompt(args.join(" "));
}
```

Copy the [Pi example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.pi.yaml),
set its `argv` to `[node, /absolute/application.mjs]`, and configure your before
and after policies. Its included commands are neutral. Then run:

```bash
target/debug/aw config validate --config /absolute/aw.pi.yaml
target/debug/aw run --config /absolute/aw.pi.yaml --agent pi -- 'Your task'
target/debug/aw service status --config /absolute/aw.pi.yaml
target/debug/aw service stop --config /absolute/aw.pi.yaml
```

`--agent` selects your configuration target; its `adapter` remains `pi`.
`--native-settings`, `--native-profile` and `--native-state-dir` are not Pi SDK
options. AW validates the installed SDK versions before binding, waits for the
factory and installed callbacks, and then reports `AW pi native hooks ready`.
The application task must stay in that foreground worker. For replacement
new/resume/fork/import sessions, use the `createSession` supplied to `run` so each
factory result gets the same Hook composition. Existing before denial/mutation
and after replacement remain authoritative; AW after observes the final result.
Blocked or invalid/pre-aborted tools have no after callback in Pi.

For Tokenless, use the Pi SDK target in the [shared optimization example](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml).
Keep security checks before `pre_tool` and observers/custom Hooks before the final
`post_tool` replacement. Retry reasons reach the model; only a fresh tool call can
execute the suggested command. PostTool replaces one successful text block while
preserving SDK metadata. A failed replacement returns a tool error even under
`report`. The model can continue the same prompt. Raw native
Hooks cannot supply replacements. AW uses a fresh invocation UUID for pairing,
retains the original tool ID in `native`, and closes events on early denial.

See the [adapter contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/adapters/pi-adapter.md)
for exact callback semantics, identity, cancellation, capacity and reproducible
SDK acceptance. Exit Agents and stop the original service before changing policy;
retain/remove the audit state using the same local-service cleanup procedure.

For strict output inspection, set the sec-core `scan_tool_output` step to
`on_error: withhold_result`. Both Pi packages must have the same stable version
from 0.84.2 through 1.5.2, inclusive. Later releases require a new AW
acceptance check before strict admission. On versions with `Agent.processEvents`,
strict checks and replacements suppress intermediate updates for matching tools. Other tools retain native
streaming. For a strict check, subscribers
and the model receive the detached JSON result the Provider inspected,
including effective native after-callback overrides and metadata. For example,
a native `Map` with entries serializes to `{}` and reaches subscribers as an
empty object. Tools that need to expose named metadata fields should return a
plain JSON object. A native after callback that overrides only content drops
the previous structured output. After a scanner fault, the session can continue
with its next prompt.

When a successful tool returns one text block and the same string in
`structuredContent.output`, AW applies the replacement to both fields and
preserves the other fields from the checked JSON snapshot. A successful
replacement under `report` also uses this snapshot, so later changes to
tool-owned metadata cannot affect final subscribers. For example, sec-core
`output_mode: mask` can redact a sensitive substring and keep the rest of a
command's output.
A tool with only a text block keeps its single-field replacement. If the
structured output differs, AW projects only the text block. When sec-core
cannot safely replace the result, Pi discards the full result, including details
and structured output. Only the failed call receives a tool error. A report-only
observer failure preserves native delivery.

## Application-owned worker availability

`runPiWorker` binds one AW Task to each session created by the worker factory.
If the first attachment wait expires, the worker keeps serving text. Without a
current policy the bridge denies tools locally and rejects submissions when
input checking is configured. The controller continues discovery in the
background.

If an admitted session loses AW, unrelated tools keep working. A tool that
needs a pre-check or a protected result receives a local error. If execution
already started, the bridge withholds unchecked output and never retries the
tool. Protected calls also require the native event dispatch hook so partial
output can be suppressed. Once connected again, create a fresh session in the
same worker to adopt the new policy. An existing session keeps its original
policy boundary across prompts.

## Single-use Bash approvals

Application-owned workers can request a single decision for Pi's built-in `bash`
on matching Coding Agent/Core versions **0.84.2, 1.3.0 and 1.5.2**. Install the
matching AW core and Pi adapter packages and configure the structured Provider
that implements your confirmation and optional sandbox launcher operations.
Under `spec.events`, select Bash and place the launcher last:

```yaml
tool.before:
  enabled: true
  required: true
  match: { tools: ["native:pi:bash"] }
  approval_timeout_ms: 30000
  steps:
    - { id: confirm, provider: policy, operation: confirm, effects: [ask], on_error: block }
    - { id: wrap, provider: policy, operation: wrap, effects: [replace_input], on_error: block }
```

The `confirm` operation can return `ask`. Omit `wrap` to execute the approved
original command. For a deployment descriptor, run:

```bash
aw config descriptor --config /opt/app/aw.yaml --agent pi \
  --profile pi-worker-approvals > /opt/app/pi-approvals.json
```

Supply your application's approval UI when starting the SDK worker:

```javascript
import { runPiWorker } from "@anolisa/aw-sdk-pi";
import { confirmToolCall } from "./approval-ui.mjs";

await runPiWorker({
  application: "/opt/app/worker.mjs",
  configFile: "/opt/app/aw.yaml",
  descriptorFile: "/opt/app/pi-approvals.json",
  onApprovalRequested: (request, signal) => confirmToolCall(request, signal),
});
```

Display the session, native tool call ID, absolute working directory and verbatim
`request.toolCall.rawInputJson`. Return `allow_once`, `reject_once` or `cancelled`,
and dismiss the prompt when `signal` aborts. The native permission callback
can veto the original command before AW presents it. After approval, the
configured launcher can supply the arguments for that same execution.

Use a model with the `openai-responses` API. Start the worker before importing
Pi's Responses module. AW verifies the installed parser and compares its final
argument string with the complete streamed text and validated Bash input.
Other transports and missing or inconsistent final text block approval.
Descriptor compilation and worker registration require every approval step
to select only Bash. If the policy also replaces input, put `replace_input`
after `ask` as the final step. Duplicate JSON member names at any depth,
including equivalent escaped spellings, stop the call before presentation.
Missing text, numeric precision loss, changed
calls, tool overrides, cancellation and expiry prevent execution. An unattended
worker rejects policies requiring `ask` during admission. On these releases
`tool_call` extensions own their permission dialogs. The approval profile
covers policy-triggered `tool.before`; it exposes no `permission.request` route.

## Native startup and idle policy updates

A native Node host can prepare AW once at startup, then run the existing
`createSession` factory with `runWorker` or `run` in its own process. Keep `aw.yaml` in its
working directory; target `pi` must identify the factory application and its
installed SDK packages. Add the following bootstrap to the native host and
restart it once. Run the host with `node native-host.mjs`.

```javascript
import { execFileSync } from "node:child_process";
import { pathToFileURL } from "node:url";

const aw = "aw";
const prepared = JSON.parse(execFileSync(aw,
  ["instance", "prepare", "--agent", "pi"], { encoding: "utf8" }));
Object.assign(process.env, prepared.environment);
try {
  const { runNativeWorker } = await import(pathToFileURL(prepared.command.args[0]));
  await runNativeWorker({ application: prepared.command.args[1], args: prepared.command.args.slice(2) });
} finally {
  execFileSync(aw, ["instance", "release", "--binding", prepared.binding]);
}
```

After the host reports Ready, use `aw update --agent pi` from the
configuration directory. Each session retains one immutable policy through
its prompts, tool callbacks and disposal. Updates reject an open session,
application factory preparation or unconfirmed cleanup; close every session
before updating. Newly created sessions adopt the new policy, including
input and Skill checks. Strict output updates still require both Pi packages
in the same supported release line. A preparation failure leaves dispatch disabled; release only after
all sessions have closed. For an application exporting `run(session, context)`, the
native helper creates the initial managed session and supplies `createSession`
and `closeSession` in `context`. Close every active session before updating the
instance; remaining sessions are closed when `run` returns. `input.submit`
continues to require `runWorker`, including after a policy update.

## Check Chat Completions requests

Pin Coding Agent, Agent Core and `@earendil-works/pi-ai` to 1.3.0. For a
`runWorker` application using an `openai-completions` model, export the public
`streamSimple` or `stream` as `awModelStream` and assign that same function to
each session before returning it. The application supplies authentication.
This factory example assumes an existing OpenAI Chat Completions model
selection and an `OPENAI_API_KEY` in the worker environment.

```js
import { streamSimple } from "@earendil-works/pi-ai/api/openai-completions";

export const awModelStream = streamSimple;

export async function createSession({ sdk, cwd }) {
  const result = await sdk.createAgentSession({ cwd });
  result.session.agent.getApiKey = () => process.env.OPENAI_API_KEY;
  result.session.agent.streamFunction = awModelStream;
  return result;
}
```

Use the existing managed launcher or select `modelRequests: true` in
`runPiWorker` for cooperative attachment. Compile its descriptor with
`--profile pi-worker-model`. The ordinary and approval profiles keep their
existing scope. A missing or mismatched sender prevents guarded work.
A cooperative model worker refuses prompts until its Task acknowledges the
policy, even when startup tool rules are available. After attachment, open a
new session to submit the prompt again.

Enable `model.before_request` with a Provider step supporting `observe` and
`block`. For enforcement, require the event and use `on_error: block`.
With `report`, a Provider error may allow the send. A denial ends the native
stream with an error before HTTP dispatch. Each transport retry receives a
new attempt number under the same request ID. AW passes the final model name
and SHA-256 digest of the serialized body without sending the body or headers
to the Provider.

Coverage follows the selected session stream through the main conversation
and tool continuations. Default model routing, custom fetch functions, HTTP
redirects, compaction summaries, background jobs and independent model calls
are outside this contract.

## Check user submissions

Use the [Pi submission example](../../../../../src/aw/crates/aw-service/examples/aw.pi-submission.yaml)
with a resident factory exporting `runWorker`. Replace the executable and sec-core
socket paths, retain your application's model/auth configuration, and launch with
`aw run --config /absolute/aw.pi-submission.yaml --agent pi -- 'Your task'`.
This single Pi configuration checks text, Skill, and PII at submission; scans
`bash` inputs and commands before execution; and scans final tool output with
`withhold_result` on scanner failure. Map and match additional native tools before
relying on the example to protect them. Start sec-core separately and authorize
the Skill directories used by the worker.
The application exposes its existing factory plus this worker entrypoint:

```javascript
export async function createSession({ sdk, cwd }) {
  return sdk.createAgentSession({ cwd, agentDir: "/absolute/existing-pi-agent-directory" });
}

export async function runWorker({ args, withSession }) {
  await withSession({ cwd: process.cwd() }, async (session) => {
    await session.prompt(args.join(" "));
  });
}
```

`session.prompt(text, options)` awaits the configured `scan_prompt` and
`scan_user_input` steps before entering native prompt execution. The original text,
including Chinese, whitespace and empty strings, reaches Pi unchanged. A policy
denial or `on_error: block` failure rejects the promise; catch it to submit another
prompt in the same session. `on_error: report` records the failed check and continues.
A rejected check calls `preflightResult(false)` when provided.

When input checking is configured, the supported source is interactive text.
Images/attachments, `input`, `context` and `before_provider_request` extension handlers,
expanded slash commands other than the checked `/skill:name` path below,
`steer`, `followUp`, `sendUserMessage`, `sendCustomMessage`, direct Agent submission
and concurrent prompts are rejected. Use `expandPromptTemplates: false` to submit
literal slash text. Native prompt options are retained; model continuations and
tool retries remain part of the existing execution and do not create submissions.
The final Agent prompt must contain the exact checked user text. Context and
provider-request transformations are rejected because they can rewrite that text
after this check. Applications
using these unsupported input paths must remove the input event or use a supported
text-only factory. Direct `Agent.transformContext` and `Agent.convertToLlm` callbacks
must preserve the ordered user-message content, including existing history;
`Agent.onPayload` must leave the serialized request unchanged. AW isolates callback
inputs/outputs and rejects rewrites before delivery. Callback slots are fixed for
the managed session. Conversions that add user messages, including custom/summary
messages, require a factory without input checking. Without `input.submit`, existing
Pi input modes and callbacks remain available.

Await `session.abort()`, `session.dispose()` or the factory's `close()` to cancel
and release a managed task. Cancellation is terminal for that session: create a
fresh factory session afterward. Teardown waits up to 12 seconds for native abort,
pending prompt/check cleanup and disposal, then releases the AW scope. A failed
cleanup requires worker restart. A late scan reply cannot dispatch a model request.

## Validate Skill submissions

Use a Pi-specific configuration for `input.submit/check_skill`, such as
`aw.pi-submission.yaml`. The Provider declares this event as Pi-only; selecting
Qoder SDK, QwenPaw or another Adapter from the same configuration fails admission
before native hooks are ready, with either `on_error: block` or `report`.
Input events have no Agent selectors. Run other Agents with a separate configuration
that omits this input Skill step while retaining their prompt/PII steps and applicable
tool-time Skill checks. Give the configurations distinct `metadata.name` values when
using automatic daemon paths, or distinct explicit `state_dir` and endpoints.

Enable `config.skill: true` and put `check_skill` before `scan_prompt` and
`scan_user_input` on `input.submit`, as in the submission example above. Authorize
and sign each canonical Skill directory using the [Skill Ledger](../../../../user-guide/en/agent-sec-core/skill-ledger.md).
Then submit `/skill:name optional arguments` through the managed `session.prompt`.
A valid signed Skill reaches the model; denied trust, changed source and a failed
required check reject the prompt before model transport.

For the verified matching Coding Agent/Core releases from 0.84.2 through 1.5.2,
AW selects the first matching object from the session's
actual `resourceLoader.getSkills()`, fixes its directory `SKILL.md` text, and uses
the SDK frontmatter parser and native command format. The final expanded text,
including arguments, passes through all input checks. Native submission receives
`expandPromptTemplates: false`, so it cannot select or expand a second object.
Files are bounded to 1 MiB and rechecked after policy evaluation. The Provider also
uses the existing V2 Ledger `manifestHash` to authenticate the local manifest,
then compares its `fileHashes["SKILL.md"]` with the captured raw-file digest.
This prevents directory swaps or forged manifest labels from approving another
snapshot, using the existing backend interface. See the [Provider contract](../providers/sec-core.md#validate-skills-before-loading)
for artifact access and limits. Use `on_error: block` for required Skill trust. A source change
or unresolved source rejects adoption, including with `on_error: report`.

Ordinary text and explicitly literal slash text carry explicit no-Skill metadata;
`check_skill` returns `skill_not_requested` without contacting the Ledger. Unknown
Skills, flat Markdown files and a same-named extension command have no checked
source. Automatic context injection, direct file reads and Skill commands need
policies at their own execution points. A bare pi-agent-core application must
supply its business Skill loader before this Coding Agent source contract applies.


## Task observation

With `evidence` enabled, each acknowledged managed session owns a bounded observation
worker. Configured native Hook calls contribute callback metadata; session close drains
pending reads and releases its source-session claims. A failed evidence query does not
block an otherwise admitted tool call. Pi and Claude SDK retain the existing source
identity limits: callback association remains `unverified`, coverage remains `unknown`,
and AW does not claim that AgentSight history belongs to this SDK session. Empty tool
policies do not add synthetic observation callbacks for these adapters.
