# Qoder SDK

[中文版](../../../zh/aw/agents/qoder-sdk.md)

Use this guide to integrate `@qoder-ai/qoder-agent-sdk` (`1.0.56` / Worker
`1.1.78` verified baseline; `1.0.57` / Worker `1.1.81` for the final tool-result
gate) with AW on Node.js 22+. The optional [shared worker preload](#bind-tools-inside-a-shared-nodejs-daemon)
has a higher minimum version. For application-owned startup with explicit
`native_fallback`, see the [TypeScript SDK](../deployment/native-sdk.md).

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed resident worker | `aw run --agent sdk` + `AW_QODER_SDK_BRIDGE` | `input.submit`, `tool.before`, `tool.after` (`replace_result`, `withhold_result`), `check_skill`, `compact.before`, managed MCP, `awExecutionFactory`, `awNativeExecutionFactory` |
| Application-owned startup | `aw instance prepare --agent sdk` + `aw update` | Keep `node /absolute/application/worker.mjs`; update policy while idle |
| Single-use Bash approvals | `@anolisa/aw-sdk-qoder` (`createQoderBashBridge`, `qoder-bash-approvals`) | Direct foreground Bash Query with `permission.request`, `tool.before` `ask`, and `post_permission` |
| Final tool-result gate | `aw run` on SDK `1.0.57` / Worker `1.1.81` | Required `security.violation` (`on_error: block`) before native request encoding |

### Context compaction (`compact.before`)

Managed SDK `1.0.56` with Worker `1.1.78` supports `compact.before` on ordinary
Query routes (`best_effort` compaction observer). Each `PreCompact` callback
waits within budget and reports session, trigger, and a fresh operation ID
without transcript content, paths, or custom instructions; observer failures
leave compaction running. Cooperative bridge, reloadable tool-only mode, and
final-result profiles do not register this callback.

## Dependencies and factories

1. Install `@qoder-ai/qoder-agent-sdk@1.0.56` in your application directory and
   retain SDK authentication. (AW accepts other releases with required native
   interfaces and verifies package identity, Hook dispatch, invocation identity,
   and cleanup.)
2. Add a `qoder-sdk` target under `spec` in `aw.yaml`:

```yaml
agents:
  sdk:
    adapter: qoder-sdk
    argv: [node, /absolute/application/worker.mjs]
```

3. Route both `startDaemon` and `createQuery` through `AW_QODER_SDK_BRIDGE`,
   handle `SIGTERM`/`SIGINT`, and close both in `finally`:

```javascript
import { startDaemon, query, accessTokenFromEnv } from "@qoder-ai/qoder-agent-sdk";
import { pathToFileURL } from "node:url";

const prompt = process.argv[2];
if (!prompt) throw new Error("A prompt is required");
const bridge = process.env.AW_QODER_SDK_BRIDGE
  ? await import(pathToFileURL(process.env.AW_QODER_SDK_BRIDGE)) : undefined;
const makeQuery = bridge ? bridge.createQuery : async (request) => query(request);
const makeDaemon = bridge ? bridge.startDaemon : startDaemon;
let daemon, current, stopping = false, cleanup, initialized;
function close() {
  return cleanup ??= (async () => {
    // Creation failures are reported by the main task; still close its daemon.
    await initialized.catch(() => {});
    try { await current?.return(); }
    finally { await daemon?.stop(); }
  })();
}
function stop() {
  stopping = true; // A service also closes its HTTP/queue admission here.
  void close().catch(error => { console.error(error); process.exitCode = 1; });
}
process.on("SIGTERM", stop);
process.on("SIGINT", stop);
initialized = (async () => {
  daemon = await makeDaemon({ auth: accessTokenFromEnv() });
  if (!stopping) current = await makeQuery({ prompt, options: {
    daemon, cwd: process.cwd(), settingSources: [],
  } });
})();
try {
  await initialized;
  if (!stopping) {
    for await (const message of current) {
      if (stopping) break;
      console.log(JSON.stringify(message));
    }
  }
} finally {
  try { await close(); }
  finally {
    process.removeListener("SIGTERM", stop);
    process.removeListener("SIGINT", stop);
  }
}
```

## Launch and validate

1. Validate `aw.yaml`, run the worker, and verify status (for `sec-core`
   composition, start from
   [aw.sdk-security.yaml](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
   and start `sec-core` first):

```bash
aw config validate --config /absolute/aw.yaml
aw run --config /absolute/aw.yaml --agent sdk -- "Your task"
aw service status --config /absolute/aw.yaml
aw service stop --config /absolute/aw.yaml
```

2. Confirm `startDaemon()` and `createQuery()` report readiness, then run
   [native validation](../validation.md) for allow, block, post failure, and
   cleanup.

### Skill validation rules (`check_skill`)

Configure `check_skill` on `tool.before` for `Skill` using
[Skill validation before loading](../providers/sec-core.md#validate-skills-before-loading)
and authorize canonical source directories in `sec-core`:

- `settingSources` controls catalogs: `user` and `project` enable their
  catalogs (project settings can enable `.agents/skills`); `local` adds none.
  Duplicate names across enabled directories (including case variants or
  unloadable assets) return `skill_resolution_error`—use unique names or narrow
  `settingSources`. Model-only Skills remain supported.
- Local Workflow scripts (`workflow.js`, `index.js`, or other filenames) inside
  enabled user/project sources return a resolution error because Worker converts
  them to Skills without proving signing roots; remove them or exclude their
  source before enabling required Skill checks.
- Once a Query attempts native `Read` with project sources enabled, later Skill
  checks return `skill_resolution_error` (even after failed/denied reads or idle
  updates) because the Worker can cache dynamically discovered Skills. Start a
  new Query or create the Query with `settingSources: ["user"]`.

## Start from the application

1. Before importing the bridge or creating a daemon/Query, prepare the instance
   once (treat preparation failure as fatal; every protected Query—new or
   resumed—must use the bridge):

```javascript
import { execFileSync } from "node:child_process";

const instance = JSON.parse(execFileSync("aw", [
  "instance", "prepare", "--agent", "sdk",
], { encoding: "utf8", timeout: 30000, maxBuffer: 1048576 }));
Object.assign(process.env, instance.environment);
```

2. From the directory containing `aw.yaml`, start your worker normally; from
   another terminal, inspect status and update after closing all active Queries
   (use `--instance INSTANCE` for multiple workers):

```bash
node /absolute/application/worker.mjs
aw service status --config aw.yaml
aw update --agent sdk
```

3. After all Queries close and the daemon stops, release the instance in
   `finally`:

```javascript
execFileSync("aw", ["instance", "release", "--binding", instance.binding],
  { encoding: "utf8", timeout: 10000 });
```

## Bind tools inside a shared Node.js daemon

The optional preload requires [`module.registerHooks`](https://nodejs.org/api/module.html#moduleregisterhooksoptions).
Use Node.js 22.15.0 or later in the 22.x line, or Node.js 23.5.0 or later.
Installation fails before the worker starts if the API is unavailable.

The experimental `@anolisa/aw-sdk-qoder/session` preload propagates a
trusted session binding in one Node.js worker. Keep per-call authorization
in the public `PreToolUse` Hook and native permission checks. A tool can
inspect a file before this Hook runs. Enforce private file access at the
resource and reject missing markers there.

The worker must import `AsyncLocalStorage` from the ESM `async_hooks` module
and enter the same store with the native session ID for each tool. The first
registered ID selects that store without a calibration Query. Other imports
keep the Node implementation. Verify each build before deployment. Tests with
SDK 1.0.56 and Worker 1.1.78 covered Read, Write and foreground Bash on
Global and CN. Verify tool results as well as session completion. Concurrent
sessions that reused a tool call ID had intermittent shell failures with
and without the preload. The adapter does not use tool call IDs.

File metadata checks such as `stat` can run outside a binding during
session recovery. Check background work, child processes and kernel
enforcement separately.

1. Use a trusted manifest for the absolute worker path and its lowercase
   SHA-256 digest. For direct startup, set `launcher` to `undefined`. For an
   ESM launcher, use `{ path, sha256, runtimePath }` with absolute paths and
   the approved launcher digest. Load the following module with `--import`
   in the `executableArgs` of `startDaemon`. Keep existing arguments.

   ```js
   import { installQoderSessionDispatch } from "@anolisa/aw-sdk-qoder/session";

   const dispatch = installQoderSessionDispatch({ runtimeSha256, launcher });
   ```

2. Wait for daemon readiness and `dispatch.loaded`. The flag confirms that
   the verified worker requested the scoped import. Stop the daemon on
   failure or timeout. Before each new or resumed session, send the exact
   native ID (`resume ?? sessionId`) and the trusted binding to this worker
   through a private host channel. In the worker, bind the admitted Task
   and original key with a carrier that supports `bindSession`. The released
   0.3.1 SDK lacks that method.

   ```js
   const binding = carrier.bindSession(task, sessionKey);
   const release = dispatch.bind(nativeSessionId, binding);
   ```

3. Acknowledge registration only after `bind` succeeds. Require confirmation
   for this daemon and session before **every** submission. Before the first
   match, an unknown ID can run without a marker. Reject unconfirmed work at
   the host. Never infer a binding from model output or tool arguments.
4. Stop new submissions and call `binding.close()` to reject new dispatches.
   Keep the registration while requests are queued or running. Honor native
   cancellation. After all requests drain, call `release()` and retire the
   Task. An early release can leave work unmarked or attach it to a new
   binding. `dispatch.active` counts only calls inside the adapter. Release
   all registrations before `dispatch.close()`. To disable the preload,
   restart the daemon without it.

## Native configuration

- **Preserved native settings**: Ordinary resident Queries keep user/project/
  local settings, unknown keys, plugins, MCP config, Hook order, permissions,
  and sessions without modifying SDK or Worker files (verified on SDK `1.0.54` /
  Worker `1.1.74` and SDK `1.0.56` / Worker `1.1.78`). Application entries
  support `.js` and `.mjs`.
- **Hooks must stay enabled**: Initialization rejects `disableAllHooks: true`,
  `hooksConfig.enabled: false`, `hooksConfig.headlessFastMode: true`, and
  `headless-fast-hooks`. AW checks inputs at `PreToolUse`; later native Hook or
  permission rewrites are not rechecked before execution, and AW preserves
  native denials.
- **One-shot prewarming**: Call `await bridge.startup({ options })`, recheck
  Scope validity at `warm.query(prompt)`, and call `await warm.close()` if
  unused or before an idle policy update. See
  [traffic readiness](../deployment/lifecycle.md#prepare-before-accepting-traffic).
- **In-process and external MCP**: Native in-process SDK MCP servers keep schema
  defaults and transforms. AW checks the parsed input and final SDK response.
  If a mandatory `replace_input` step selects one of these tools, AW rejects
  the Query before activation. Register that server with the managed factory.
  Direct external MCP settings expose only public Hook arguments. Use the
  [remote MCP factory](#remote-mcp-clients) for checks at dispatch.
- **Pilot launchers**: Grant runtime wrappers via `qoder_sdk.runtime_launchers`
  and preserve preload assets and environment. Explicit `declarative_plugins: true`
  and `awNativeExecutionFactory` keep their restrictive profiles.

## Application constraints

| Item | Requirement |
| --- | --- |
| Shutdown | Handle `SIGTERM`/`SIGINT` in ordinary and `--reloadable` workers; stop admission and drain cleanup before exiting (otherwise AW forcibly reclaims remaining SDK children). |
| Factory coverage | Route every protected Query through the bridge; direct native factories bypass AW. |
| Native settings | Ordinary resident Queries retain native config; declarative/command-consumer profiles keep restrictions; runtime wrappers/imports require [execution-asset grants](../configuration.md#qoder-sdk-execution-assets). |
| Permissions and input | Preserve native denial; public Hook input is checked, subsequent native rewrites are unchecked. |
| Environment and auth | Queries sharing a daemon cannot override env/auth; use `daemon.auth()` or separate daemons. |
| Post checks | Ordinary resident Queries replace one text slot via `updatedToolOutput` (including `/file/content` in `Read` results while preserving file metadata); [failed foreground Bash](../deployment/native-sdk.md#configuration-driven-qoder-integration) uses a block reason retaining exit code in text only; `withhold_result` closes delivery on check failure. `--reloadable` is observation-only. |
| AgentSight | Each acknowledged Query owns bounded callback observation; native session/tool association is verified, while AgentSight process identity requires separate verification. |
| Worktree | Ordinary callbacks carry parent Query `cwd`, so cwd-sensitive policies cannot use worktrees; restricted mode rejects them. |

Cleanup waits for Query, Hook, permission, credential, and MCP callbacks to
drain. Failed or timed-out private lease cleanup fences new work until worker
restart.

## Managed MCP and private execution

- Create one fresh server per Query with `await bridge.createSdkMcpServer(options)`
  (`parentIdentity: "required"` is rejected). AW rejects schema default or
  transform mutations to approved arguments before entering the handler; post
  failures use `withhold_result` while preserving structured results.
- Opt into private execution with `options.awExecutionFactory`: handlers consume
  `executionEnvironment()`, and results are redacted before Post and delivery
  (built-in Bash has no environment injection seam). See
  [private execution](../../../../../src/aw/docs/design/en/adapters/private-execution.md)
  and [structured MCP](../../../../../src/aw/docs/design/en/adapters/structured-mcp.md).

### Remote MCP clients

Use the resident bridge and `@anolisa/aw-sdk-qoder` from the same source build.
Connect the MCP client to the trusted `catalog` server over HTTP or SSE.
Use the managed daemon, bridge and prompt from the startup example.
Supply your message consumer as `consume`. Create a fresh server for each Query.

```javascript
import { createQoderRemoteMcpServer } from "@anolisa/aw-sdk-qoder";
import { z } from "zod";

const catalog = await createQoderRemoteMcpServer(bridge, {
  server: "catalog",
  tools: [{ name: "read", description: "Read an item", inputSchema: { key: z.string() } }],
  callTool: ({ tool, arguments: args }, { signal }) =>
    client.callTool({ name: tool, arguments: args }, undefined, { signal }),
});
const current = await bridge.createQuery({
  prompt, options: { daemon, cwd: process.cwd(), settingSources: [], mcpServers: { catalog } },
});
try {
  for await (const message of current) consume(message);
} finally {
  await current.return();
}
```

For a `mcporter` client, implement the same callback. Forward the supplied
`{ server, tool, arguments }` once and pass the abort signal to the transport.
Return the complete MCP result. The application owns connection setup and
shutdown. A shell command alone provides no inner MCP identity.

The event reports `tool_name: mcp__catalog__read`. To select this tool, set
`match: { tools: ["native:qoder-sdk:mcp__catalog__read"] }` on the policy step.
A denial or failed mandatory check must leave the client's call count at zero.
The client receives the approved arguments only after the final `tool.before`
reply confirms the rewrite. The Worker supplies Query identity only.
The factory rejects `parentIdentity: "required"` and public-Hook bridges.
The public `native_fallback` route cannot guarantee `withhold_result`.

Only one text block without `structuredContent` supports `replace_result`.
AW closes the affected Query before delivery if a mandatory writer lacks
a safe text slot or the normalized event cannot retain the text projection.
If only `best_effort` writers with `on_error: report` apply, AW logs a diagnostic
and keeps the original result. Never retry a call to recover a withheld result.

## Native Bash command consumers

Use `options.awNativeExecutionFactory` when built-in Bash must run through an
application-owned credential consumer (rejected by `--reloadable`).

1. Grant the wrapper executable in
   [execution-asset configuration](../configuration.md#qoder-sdk-execution-assets).
2. Merge `nativeBashOptions` into your Query factory (keep `daemon`, `cwd`,
   `settingSources: []`, explicit `canUseTool`, and `permissionMode` of
   `default` or `acceptEdits`; `bypass`/`auto` are rejected):

```javascript
export function nativeBashOptions(bridge, approveTool, acquireConsumer) {
  return {
    permissionMode: "default",
    canUseTool: approveTool,
    awNativeExecutionFactory: async (context, control) => {
      const consumer = await acquireConsumer(context, control);
      return {
        version: bridge.NATIVE_COMMAND_WRAPPER_VERSION,
        commandWrapper: {
          executable: consumer.executable,
          ticket: consumer.ticket,
        },
        settle: (control) => consumer.settle(control),
        release: () => consumer.release(),
      };
    },
  };
}
```

Consumer contract:

- The ticket must be 16–256 base64url characters, opaque, and short-lived; the
  admitted executable receives `[ticket, base64url(originalCommand)]`, binds the
  ticket to that command, isolates credentials, preserves exit status, and
  redacts output.
- Application Hooks and `canUseTool` cannot rewrite approved input (returning a
  different `updatedInput` denies the call and releases the unused ticket). Note
  that SDK `1.0.56` / Worker `1.1.78` passes parsed JS numbers to `PreToolUse`
  and `canUseTool` (rounding `9007199254740993` to `9007199254740992`), so
  public callbacks alone cannot attest original numeric tokens for single-use
  approvals.
- `settle({ signal })` must confirm the process tree and consumer finalizers
  ended (including after timeout-backgrounding) before `release()` revokes the
  ticket. Failed settlement or cleanup fences the worker until restart. See
  [execution design](../../../../../src/aw/docs/design/en/adapters/private-execution.md#native-bash-consumers).

## Single-use Bash approvals

`createQoderBashBridge` opens a fresh direct foreground Bash Query against
global SDK `1.0.56` and Worker `1.1.78` (verifying both fingerprints; compile
offline descriptors with `--profile qoder-bash-approvals`). Only this direct
entrypoint offers `post_permission` (Bash only, `default` permission mode, empty
`settingSources`).

```javascript
import { createQoderBashBridge } from "@anolisa/aw-sdk-qoder";

const bridge = await createQoderBashBridge({
  configFile, target: "app", cwd, onApprovalRequested,
});
try {
  const query = await bridge.query({ prompt, options: {
    auth: { type: "accessToken", accessToken: { envVar: "QODER_PERSONAL_ACCESS_TOKEN" } },
    canUseTool: authorizeNativeBash,
  } });
  for await (const message of query) consume(message);
} finally {
  await bridge.close();
}
```

Approval rules:

- Both `permission.request` (native `canUseTool`) and `tool.before` (`ask`)
  reach `onApprovalRequested(request, signal)`. Display
  `request.toolCall.rawInputJson` and effective directory, return `allow_once`,
  `reject_once`, or `cancelled`, and withdraw the prompt on abort.
- Each Query admits **only its first Bash call** (start a new Query for another
  shell call because `cd` can change Worker cwd while later Hooks still report
  launch cwd). `dir_path`, PTY, and explicit background calls are rejected. If a
  timeout backgrounds Bash, the bridge awaits `stopTask` before closing; a
  failed stop keeps the Scope owned until process exit—check for surviving Bash
  processes before restarting.
- Terminal Provider rewrites are published after native authorization; AW
  preserves native deny rules and `canUseTool` vetoes (with `tool.before`
  only, supply a native authorizer for launcher handoff).
- Numeric integrity: The bridge uses `checkNativeApprovalInput(raw, input, true)`
  and verifies exact finite binary64 representation (preserving `1000.5` and
  digits inside command strings; rounding inputs like `9007199254740993` or
  `1234.5678901234567890123` fail before presentation or execution).

## Final tool-result gate

SDK `1.0.57` / Worker `1.1.81` on Linux `arm64` and `x64` supports an opt-in
`security.violation` gate (`required: true`, `on_error: block`; keep `tool.after`
observation-only with `on_error: report`) for one foreground Bash Query under
`aw run` with managed daemon, string prompt, `settingSources: []`,
`persistSession: false`, `tools: ["Bash"]`, and `model: "auto"`.

- AW verifies SDK/Worker fingerprints, installs process-local loader patches
  (leaving package files intact), and checks the serialized legacy request right
  before native encoding. Denial, timeout, invalid identity, Provider error, or
  changed replay bytes substitute `AW withheld the final tool result`; altered
  original context or uncovered envelopes abort dispatch.
- Requires global package and native legacy transport; custom models/transports,
  context mutation, MCP, plugins, background tools, extra turns, compaction, and
  policy updates are unsupported. Five `final-1.0.57-*` cases in the
  [native matrix](../../../../../src/aw/tests/native-matrix.json) cover live
  hosted verification.

## Updates and long-running work

- **Ordinary mode**: Close all Queries first, then run `aw update`
  ([policy updates](../deployment/policy-updates.md)).
- **Restricted `--reloadable`**: Updates between requests in one Query (requires
  explicit daemon, `msg_lifecycle_v1`, and native idle confirmation; rejects
  strict Post, private leases, goals, background scheduling, and worktrees).
  Consume Query output continuously (call `close()`/`return()` if stopping);
  retains 1,024 Hook associations and 64 active claims per kind. See the
  [update contract](../../../../../src/aw/docs/design/en/runtime/policy-reload.md).
