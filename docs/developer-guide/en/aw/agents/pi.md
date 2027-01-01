# Pi SDK

[中文版](../../../zh/aw/agents/pi.md)

Use this guide to integrate Pi Coding Agent / Agent Core SDKs (Node.js
`>=22.19.0`; 24 matching pairs from `0.84.2` through `1.5.2` verified) with AW
via managed launch (`aw run`), native startup (`aw instance prepare`), or the
application-owned SDK worker (`runPiWorker`). Build AW with the
[integration tutorial](../integration.md) first, and run source examples from
`src/aw`. The native Pi CLI is not launched by this adapter.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed foreground worker | `aw run --agent pi` | `input.submit` (with `runWorker`), `check_skill`, `tool.before`, `tool.after` (`replace_result`, `withhold_result`), `compact.before` |
| Native startup + idle updates | `aw instance prepare` + `aw update --agent pi` | Keep `node native-host.mjs`; update policy between closed sessions |
| Application-owned SDK worker | `@anolisa/aw-sdk-pi` (`runPiWorker`) + `aw connect --sdk-pid` | Cooperative attach (`pi-worker-hooks`), optional single-use Bash approvals (`pi-worker-approvals` on `0.84.2`, `1.3.0`, `1.5.2`) |

### Context compaction (`compact.before`)

Managed and SDK workers observe `compact.before` when the installed extension
runner dispatches `session_before_compact` (manual, threshold, and overflow
callbacks each receive a fresh operation ID; AW waits within the event budget
before native extensions run).

- Native extensions keep cancellation and custom summary authority; `session.abort()`
  still cancels the task. Direct history edits and compaction entries returned
  by turn extensions bypass this callback.
- Set `include_compaction_context: true` on the authorized Provider binding to
  receive Pi's `messagesToSummarize` followed by `turnPrefixMessages` in
  `compaction_context.messages` (excludes retained branch entries and previous
  summary; empty, non-serializable, `> 4,096` messages, or `> 256 KiB` encoded
  selections send metadata only).
- With `input.submit` enabled, AW verifies Pi's native summary rendering and
  rejects altered user content. Use a fresh managed session when replacing the
  extension runner.

## Start a Pi SDK worker

1. Install a matching Coding Agent / Agent Core pair with a committed lockfile
   and run `npm ci`:
   - **On `0.85.0`**, also install `@earendil-works/pi-server@0.85.0` (imported
     without being declared):

```bash
npm install --save-exact @earendil-works/pi-coding-agent@0.85.0 \
  @earendil-works/pi-agent-core@0.85.0 @earendil-works/pi-server@0.85.0
```

   - **On `1.0.1`–`1.1.0`**, lock the full Pi package family to the same release
     so npm does not load an incompatible transitive `pi-codemode`:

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

2. Export `createSession` and `run` from an absolute `.mjs` module (use the
   `createSession` supplied to `run` for any new/resume/fork/import session so
   AW Hooks stay composed):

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

3. Copy the
   [Pi example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.pi.yaml),
   set `argv` to `[node, /absolute/application.mjs]`, validate, and run
   (`--native-*` flags are not Pi SDK options):

```bash
target/debug/aw config validate --config /absolute/aw.pi.yaml
target/debug/aw run --config /absolute/aw.pi.yaml --agent pi -- 'Your task'
target/debug/aw service status --config /absolute/aw.pi.yaml
target/debug/aw service stop --config /absolute/aw.pi.yaml
```

4. Verify `AW pi native hooks ready` appears before prompts run.

### Tool output, Tokenless, and strict withholding

- **Hook composition**: AW preserves rejections, input rewrites, and result
  replacements from existing Hooks; AW after observes the final result. Blocked,
  invalid, or pre-aborted tools emit no after callback. Exit Agents and stop the
  Service before changing policy. See the
  [adapter contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/adapters/pi-adapter.md).
- **Tokenless**: Use the Pi target in the
  [shared optimization example](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml).
  Place security checks before `pre_tool` and observers/custom Hooks before
  final `post_tool` replacement. A failed replacement returns a tool error even
  under `report` while the session continues.
- **Strict output inspection and partial PII masking**: Set `sec-core`
  `scan_tool_output` to `on_error: withhold_result` (requires identical stable
  Coding Agent/Core versions in `0.84.2`–`1.5.2`). On versions exposing
  `Agent.processEvents`, strict checks and replacements suppress intermediate
  streaming for matched tools and deliver the exact detached JSON snapshot
  inspected by the Provider (for example, a `Map` serializes to `{}`; return
  plain JSON objects to preserve named metadata). When a tool returns one text
  block matching `structuredContent.output`, AW masks both fields (such as
  `sec-core` `output_mode: mask`) and preserves other checked snapshot fields.
  If they differ, only the text block is projected; if safe replacement fails,
  Pi discards the full result (including details and structured output) and
  returns a tool error for that call only. Report-only observer failures keep
  native delivery.

## Application-owned worker availability

`runPiWorker` binds one AW Task per session:

- **Attach timeout**: Text serving continues, while tools fail locally and
  guarded `input.submit` requests fail until a policy is available. Discovery
  continues in the background.
- **Disconnect after admission**: Unrelated tools keep running; tools requiring
  a before check or protected result get a local error, and in-flight protected
  tools withhold unchecked output without retry (requires the native event
  dispatch hook to suppress partial output). After reconnection, create a fresh
  session in the same worker to pick up the new policy; existing sessions keep
  their original policy boundary.

## Single-use Bash approvals

Application-owned workers support single-use decisions for built-in `bash` on
matching Coding Agent/Core versions **`0.84.2`, `1.3.0`, and `1.5.2`** with the
`openai-responses` model API.

Prerequisites:

- Install matching `@anolisa/aw-sdk` and `@anolisa/aw-sdk-pi` packages.
- Start the worker **before** importing Pi's Responses module so AW can verify
  the parser.
- Scope `tool.before` and every approval step exclusively to `native:pi:bash`.
  If also rewriting input (for example a sandbox launcher), place `replace_input`
  last after `ask`. Unattended workers reject `ask` policies. This profile
  exposes no `permission.request` route (`tool_call` extensions own their own
  dialogs).

1. Configure `tool.before` in `aw.yaml` (omit `wrap` to run the approved command
   unchanged):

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

2. Compile the `pi-worker-approvals` Descriptor:

```bash
aw config descriptor --config /opt/app/aw.yaml --agent pi \
  --profile pi-worker-approvals > /opt/app/pi-approvals.json
```

3. Pass `onApprovalRequested` to `runPiWorker`. Display session, native call ID,
   absolute working directory, and verbatim `request.toolCall.rawInputJson`,
   return `allow_once`, `reject_once`, or `cancelled`, and dismiss the prompt if
   `signal` aborts:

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

For [sec-core Bash approvals](../providers/sec-core.md#bash-approval-display),
`confirmToolCall` must also show `request.reason` and
`request.toolCall.requestedPermissions` in full before offering `allow_once`.

Native permission callbacks can still veto the original command before
presentation. Other model transports, duplicate JSON keys (including Unicode
escapes), missing text, numeric precision loss, tool overrides, cancellation,
and expiry stop the call before execution.

## Native startup and idle policy updates

1. Keep `aw.yaml` in the host's working directory (`pi` target pointing to your
   factory and SDK packages), add one-time preparation to `native-host.mjs`, and
   run `node native-host.mjs`:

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

2. After the host reports Ready, close every active session and run
   `aw update --agent pi` from the configuration directory. Open sessions keep
   their policy; new sessions adopt the updated policy (including input and
   Skill checks; `input.submit` still requires `runWorker`). Release the binding
   only after all sessions close.

## Check user submissions

1. Copy the
   [Pi submission example](../../../../../src/aw/crates/aw-service/examples/aw.pi-submission.yaml),
   replace executable and `sec-core` socket paths, start `sec-core`, and
   authorize Skill directories.
2. Export `createSession` and `runWorker` from your module:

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

3. Run `aw run --config /absolute/aw.pi-submission.yaml --agent pi -- 'Your task'`.

Submission rules:

- `session.prompt(text, options)` runs `scan_prompt` and `scan_user_input`
  before native execution, preserving original text (Chinese, whitespace, empty
  strings). Policy denial or `on_error: block` rejects the promise (catch it to
  continue the session; calls `preflightResult(false)` if provided).
- **Supported boundary**: Interactive text only. Images/attachments, `input`/
  `context`/`before_provider_request` extension handlers, slash expansions other
  than checked `/skill:name`, `steer`, `followUp`, `sendUserMessage`,
  `sendCustomMessage`, direct Agent submission, and concurrent prompts fail (use
  `expandPromptTemplates: false` for literal slash text). Direct
  `Agent.transformContext` / `Agent.convertToLlm` callbacks must preserve
  ordered user-message content and `Agent.onPayload` must leave the serialized
  request unchanged.
- **Cancellation and teardown**: Await `session.abort()`, `session.dispose()`,
  or `close()`. AW blocks callbacks and model requests before native teardown.
  A native abort or disposal error, including a 12-second drain timeout, rejects
  the call. AW retires the session even on failure. Call `createSession` on the
  same worker for the next task. After native work drains, AW logs unconfirmed
  session or Scope cleanup to stderr and preserves the native outcome.

## Validate Skill submissions

1. Use a Pi-specific configuration (such as `aw.pi-submission.yaml`) because
   `input.submit/check_skill` is declared Pi-only and fails admission for other
   Adapters (give separate configs distinct `metadata.name` or distinct
   `state_dir`/endpoints).
2. Enable `config.skill: true`, place `check_skill` before `scan_prompt` and
   `scan_user_input` on `input.submit` (use `on_error: block` for required
   trust), and sign each canonical Skill directory with the
   [Skill Ledger](../../../../user-guide/en/agent-sec-core/skill-ledger.md).
3. Submit `/skill:name optional arguments` through managed `session.prompt`.

On verified `0.84.2`–`1.5.2` pairs, AW selects the first matching entry from
`resourceLoader.getSkills()`, pins its `SKILL.md` (max 1 MiB, verified via V2
Ledger `manifestHash` and `fileHashes["SKILL.md"]`), checks the expanded text,
and submits with `expandPromptTemplates: false` so native code cannot expand a
second object. Source changes or unresolved sources reject adoption even under
`on_error: report`. Plain text and literal slash text return
`skill_not_requested` without contacting the Ledger. See the
[Provider contract](../providers/sec-core.md#validate-skills-before-loading).

## Task observation

With `evidence` enabled, each acknowledged managed session owns a bounded
observation worker that drains on close. Failed evidence queries never block
admitted tool calls. Callback association remains `unverified` and coverage
`unknown`, without claiming AgentSight history belongs to the SDK session. Empty
tool policies add no synthetic callbacks.
