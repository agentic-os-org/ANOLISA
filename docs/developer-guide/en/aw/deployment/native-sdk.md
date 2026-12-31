# Application-owned Runtime SDK

[中文版](../../../zh/aw/deployment/native-sdk.md)

Use `@anolisa/aw-sdk` (Node.js 22+) or `anolisa-aw-sdk` (Python 3.11+) on Linux
when an application owns startup and needs AW policy and lifecycle control.
Both core packages provide transport, `Instance`, `Task`, `Admission`,
`TaskScope`, Deployment Descriptor loading, cooperative control, and the
framework-free Source Runtime (`@anolisa/aw-sdk/sources` and `aw_sdk.sources`).
Install AW and Providers separately; these candidate packages do not upgrade AW.

> [!IMPORTANT]
> Build AW from the same candidate revision as the language packages. Earlier AW
> releases without `aw-sdk/v1` reject connections, and cooperative control also
> requires `aw-sdk-control/v1`.

The core npm package also includes two explicit CLI-gateway subpaths:
`./codex-gateway` and `./codex-worker`. They use the Node standard library and
a Python standard-library lifecycle shim to drive the installed Codex CLI.
Importing the SDK root loads neither subpath.

## Package layout (8 candidate packages)

<a id="package-layout-7-candidate-packages"></a>

The candidate build produces 2 core packages and 6 optional framework adapter
packages (3 Python wheels and 5 npm tarballs). Obtain them from your OS
packages, release/CI archives, or a
[source build](../../../../../contribute/en/aw/building.md), then verify
artifact checksums as described in the
[installation guide](../../../../user-guide/en/aw/installation.md#get-a-package).
Each adapter package pins its matching core version. Install only the adapter
that matches your framework.

| Language | Package | Role | Primary import | Descriptor profile |
| --- | --- | --- | --- | --- |
| Python (`>=3.11`) | `anolisa-aw-sdk` (core) | Transport, `Instance`/`Task`/`Admission`/`TaskScope`, Descriptor loader, cooperative control, `LanguageSource` | `aw_sdk`, `aw_sdk.sources` | — (`adapter: sdk`) |
| Python (`>=3.11`) | `anolisa-aw-sdk-claude` (optional) | Resident Claude Agent SDK worker | `aw_sdk_claude` (`ResidentClaude`) | `claude-resident-hooks` |
| Python (`>=3.11`) | `anolisa-aw-sdk-qwenpaw` (optional) | QwenPaw native plugin and deferred after-only plugin | `aw_sdk_qwenpaw` (`QwenPawPlugin`, `AfterOnlyPlugin`) | `qwenpaw-installed-native-hooks` |
| TypeScript / Node (`>=22`) | `@anolisa/aw-sdk` (core) | Transport, `Instance`/`Task`/`Admission`/`TaskScope`, Descriptor loader, cooperative control, `LanguageSource` | `@anolisa/aw-sdk`, `@anolisa/aw-sdk/sources` | — (`adapter: sdk`) |
| TypeScript / Node (`>=22`) | `@anolisa/aw-sdk-qoder` (optional) | Public-Hook Qoder Agent SDK bridge | `@anolisa/aw-sdk-qoder` (`createQoderBridge`) | `qoder-public-hooks` |
| TypeScript / Node (`>=22.19`) | `@anolisa/aw-sdk-pi` (optional) | Resident Pi coding agent worker | `@anolisa/aw-sdk-pi` (`runPiWorker`) | `pi-worker-hooks` |
| TypeScript / Node (`>=22.19`) | `@anolisa/aw-sdk-deepseek-harness` (optional) | [Cordis Bridge](../agents/deepseek-harness.md) | `createDeepSeekBridge` | `deepseek-cordis-hooks` |
| TypeScript / Node (`>=24.16.0`) | `@anolisa/aw-sdk-openclaw` (optional) | [OpenClaw Gateway exec approval bridge](../agents/openclaw.md#single-use-approval-for-gateway-exec) | `installOpenClawExecApprovals`, `openClawApprovalPluginDirectory` | `openclaw-exec-approvals` |

Choose your integration path from this table:

| Scenario | Packages | Workflow |
| --- | --- | --- |
| Custom Python or Node.js Agent (no Rust Adapter) | Core package only | Instrument input and tool methods with `LanguageSource` ([Framework-free integration](#framework-free-integration)). |
| Existing MCP client without editing call sites | Core package only | Enable a builtin profile and launch with `aw run`, `aw instance exec`, or `aw instance setup` ([Builtin instrumentation profiles](#builtin-instrumentation-profiles)). |
| Resident framework application | Core + matching adapter | Compile a Descriptor with `aw config descriptor`, start natively, and run `aw connect --sdk-pid` ([Deployment Descriptor](#deployment-descriptor)). |

If your policy uses `aw/v1alpha2`, pass `--write-config /absolute/aw-effective.json`
to `aw config descriptor`. After admission succeeds, AW writes the exact
expanded JSON to a new private file. Pass that file as the SDK's `configFile` or
`config_file` because its bytes match `configuration_sha256` and include
Provider private settings needed for registration. Keep the file private and
regenerate it whenever you regenerate the Descriptor. The Descriptor itself
never contains Provider parameters.

```bash
aw config descriptor --config /absolute/aw.yaml --agent pi \
  --profile pi-worker-hooks --write-config /absolute/aw-effective.json \
  > /absolute/aw-pi.descriptor.json
```

## Configuration-driven Qoder integration

Prerequisites before calling `createQoderBridge`:

- Install `@anolisa/aw-sdk` and `@anolisa/aw-sdk-qoder`.
- Set `spec.daemon.endpoint` or `spec.daemon.state_dir` in `aw.yaml` to an
  explicit private absolute path. The bridge rejects configurations where both
  values are `auto`.
- If `aw.yaml` defines more than one `qoder-sdk` target, pass `target`
  explicitly. A single target is selected automatically.
- The bridge defaults to `native_fallback`. If any event is required for the
  selected target, pass `availability: "required"`. A conflict prevents initialization.

1. Import `createQoderBridge` (from `@anolisa/aw-sdk-qoder` or the compatibility
   forwarder `@anolisa/aw-sdk/qoder`) and wrap the native `query` function:

```javascript
import { createQoderBridge } from "@anolisa/aw-sdk-qoder";
import { query } from "@qoder-ai/qoder-agent-sdk";

const aw = await createQoderBridge({
  configFile: "/absolute/aw.yaml",
  query,
});
const session = aw.query({ prompt, options: nativeOptions });
for await (const message of session) deliver(message);
// At application shutdown:
await aw.close();
```

2. To skip offline CLI YAML parsing (`aw config show`), pass a
   deployment-compiled `descriptorFile`. Neither loading path starts AW or
   `sec-core`.
3. After the native application is ready and `sec-core` is prepared in the
   background, attach under the application user:

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

4. Verify that `aw connect` prints `completed`. With `daemon.startup: on_demand`,
   the command starts or reuses AW for that Node PID.

### Qoder bridge runtime rules

- **Startup events**: The bridge installs `SessionStart` and `UserPromptSubmit`
  only when `session.start` or `input.submit` is enabled. When both are
  disabled, model inference can overlap attachment and the first `PreToolUse`
  fixes the Task policy. Required admission waits up to `attachTimeoutMs`
  (default 5000 ms). Optional admission can deny a tool immediately when its
  routes are unknown. An after-only policy still uses an internal tool-before
  observation for correlation.
- **Descriptor hints**: Current `qoder-public-hooks` Descriptors include
  `observe_session_start` when `session.start` is enabled. Older Descriptors
  without that field behave as disabled. If you enable `session.start`,
  regenerate the Descriptor and restart the bridge.
- **Disconnection and policy scope**: If the first callback cannot obtain a
  policy snapshot, AW denies that tool or configured input locally; plain text
  without an input check can continue. After admission, a disconnected Query
  keeps its selectors, denies tools that need blocking or replacement, and lets
  unrelated calls continue. After reconnection, new Queries get fresh routes if
  those routes fit the installed event, assurance, and tool selectors. If a new
  route exceeds the installed subscriptions (for example, adding post-tool
  compression to a before-only deployment), AW reports
  `qoder_bridge_reinstall_required`; close the bridge, update the configuration
  and Descriptor, and recreate the bridge. AW never replays a tool.
- **Effects and failure handling**: `qoder-public-hooks` supports configured
  input and tool-before `observe`/`block`, plus tool-after `observe` and
  `replace_result`. Replacement steps run last with `on_error: report`; observers
  see the original callback result, and chained writers each receive the latest
  checked output. The adapter returns
  `hookSpecificOutput.updatedToolOutput` on `PostToolUse` for supported text
  slots and preserves other result fields. On a protected success result, if the
  Service audits a recoverable Provider failure, AW replaces the entire result
  (including metadata) with a fixed error message; the tool has already run and
  the Query can still call other tools. A failed report-only observer does not
  stop later checks. If attachment fails after execution, the bridge replaces an
  unchecked protected success result in full. AW cleanup errors do not mask
  native completion, cancellation, or iterator errors.
- **Failed Bash results**: SDK 1.0.56 / Worker 1.1.78 delivers foreground Bash
  failure diagnostics through `PostToolUseFailure`. AW can replace diagnostics
  starting with `Exit code N` (1–255) up to **10,000 UTF-16 code units**
  (including the header) by returning `decision: "block"` with the reviewed text
  in `reason`. The Worker prefixes `Error:`, preserves `is_error: true` and the
  exit code in text, and replaces structured exit metadata with
  `isHardFailure: true`. Unchanged failures keep their original metadata, and
  application callbacks still receive the original error. For longer diagnostics,
  the Worker sends a truncated prefix. AW records `incomplete_input` and skips
  the replacement Provider call. For protected results with `on_error: report`,
  AW uses the exit header and a fixed notice as the block reason if the Service
  records truncation or a recoverable Provider failure. The Query can continue
  without setting `integration.failure`. With `tool_output_mask: best_effort`, a
  failed check can still deliver sensitive original text. A resident Query with
  `on_error: withhold_result` closes before delivery. The public bridge returns
  `block` if the protected check is unavailable. Because the Worker rethrows direct
  tool exceptions after callbacks, sanitize them at source. Interrupts, PTYs,
  and background output (including timeout-backgrounded commands) are outside
  this boundary.
- **Auxiliary observation limits**: When a tool phase has no configured checks
  and auxiliary observation hits its size or callback limit, AW verifies call
  identity, records an audit gap, and lets the tool continue. An oversized
  callback outside all selectors can also continue once the Service verifies
  correlation, checks managed invocation parameters, and confirms no existing
  event holds the call. Matching checks and transport frame limits still apply.
- **Query lifecycle and environment**: `aw.query` returns a proxy that keeps
  native Query methods. Completing iteration, returning early, or calling
  `close()` closes both the native Query and its Scope; `aw.close()` closes all
  remaining Queries. Each Query uses its own `cwd` and copied environment. AW
  excludes `QODER_PERSONAL_ACCESS_TOKEN` from Hook environments; exclude other
  sensitive variables through the bridge's `environment` option. Use only one AW
  integration per Query. This bridge uses public Hooks only, with no module
  patch or preload.

## Pi worker integration

Prerequisites:

- Install `@anolisa/aw-sdk` and `@anolisa/aw-sdk-pi` on Node.js 22.19 or later
  (legacy `@anolisa/aw-sdk/pi` forwards to `@anolisa/aw-sdk-pi` when installed).
- Configure a Pi target in `aw.yaml` with an explicit daemon endpoint or state
  directory.
- Export `createSession({ sdk, cwd, args, ...options })` and
  `runWorker({ args, createSession, closeSession, withSession })` from your
  application module. Keep native model setup, settings, tools, and callbacks in
  the factory, and run protected work through `createSession` and
  `session.prompt()`.

1. Compile the `pi-worker-hooks` Descriptor at deployment (omit `descriptorFile`
   only if you want offline `aw config show` parsing):

```bash
aw config descriptor --config /absolute/aw.yaml --agent pi \
  --profile pi-worker-hooks > /absolute/aw-pi.descriptor.json
```

2. Start the worker through `runPiWorker`. The process publishes its SDK
   listener before entering the worker. Set `automatic: true` if restarted
   workers should reconnect automatically without external PID tracking
   (`automatic` defaults to `false`).

```javascript
import { runPiWorker } from "@anolisa/aw-sdk-pi";

await runPiWorker({
  application: "/absolute/pi-worker.mjs",
  configFile: "/absolute/aw.yaml",
  descriptorFile: "/absolute/aw-pi.descriptor.json",
  args: process.argv.slice(2),
  automatic: false, // Set true to reattach automatically after worker restarts.
});
```

3. Attach under the application's Linux user:

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

4. Verify that `aw connect` returns `completed`.

### Pi worker runtime rules

- **Required availability**: AW is always required for session creation.
  `attachTimeoutMs` defaults to 5000 ms. Each session uses one acknowledged
  Scope carried by an SDK Task (registration, acknowledgement, renewal, and
  release). Close each session to drain work and release its policy snapshot.
- **Version coverage**: Release support follows the Pi Adapter capability
  declaration used by `aw run`. Any installed Coding Agent and Agent Core
  release is accepted. The worker declares `withhold_result` only for an
  identical stable pair in the verified 0.84.2–1.5.2 range that exposes the
  native event dispatch seam. Releases outside that range keep tool Hooks, and
  registration rejects policies that require strict result withholding. Input
  and strict-output suites run on pinned 0.84.2, 1.3.0, and 1.5.2 releases. See
  the [Pi tool output guide](../agents/pi.md) for partial PII masking shapes.
- **Input submission**: The legacy `run(session, { args, createSession, closeSession })`
  factory supports tool policies only. Input submission requires `runWorker`. If
  you enable `input.submit` on a worker that started with tool-only policy,
  restart the worker.

## Shared admission boundary

Both TypeScript and Python export `Admission` alongside `Instance` and `Task`.

1. Install native callbacks in your Source first.
2. Create one `Admission` per native request with the installed event set,
   copied workspace, and copied environment.
3. Call `prepare()` before the earliest protected input or first tool.
4. Drain native work before calling `close()`, because `close()` cancels pending
   admission and releases the Task.

The core SDK owns bounded Ready waiting, one Task per request, cancellation, and
close. The Source owns native capture, field mapping, and effect adoption; the
SDK does not infer model dispatch or tool execution from a PID. Service, Host,
and executor own policy admission and Provider execution.

| Configured route | `required` availability | `native_fallback` availability |
| --- | --- | --- |
| `input.submit` installed | Waits for Ready up to deadline; errors propagate. | Waits for Ready up to deadline; falls back only after timeout; errors and cancellation propagate. |
| Tool-only routes | Waits for Ready up to deadline. | Fixes native fallback immediately when detached. |

The Qoder bridge and configured
[QwenPaw plugin](python-sdk.md#install-and-integrate) reuse this lifecycle. For
a generic `adapter: sdk` target without builtins, run `aw config descriptor`
with `--profile application-hooks` to select the public `aw-hook-source/v1`
capability ceiling. Automatic Source discovery and resolution remain planned.

## Builtin instrumentation profiles

Use a builtin profile to apply tool policy to an existing MCP client without
editing its call sites. Install the AW core SDK in the application environment
and keep your normal interpreter launch command.

| Profile | Verified client | Protected method |
| --- | --- | --- |
| `mcp.client.python` | `mcp` 1.26.0, 1.29.1, 1.30.0, and 2.3.0 on CPython 3.11 | `mcp.client.session.ClientSession.call_tool` |
| `mcp.client.ts` | `@modelcontextprotocol/sdk` 1.32.2, Node.js ESM | `Client.prototype.callTool` from `@modelcontextprotocol/sdk/client/index.js` |

1. Declare the SDK target in `spec.agents` in `aw.yaml`:

```yaml
spec:
  agents:
    reports-py:
      adapter: sdk
      argv: [python3, reports.py]
      sdk: {profiles: [mcp.client.python]}
    reports-js:
      adapter: sdk
      argv: [node, reports.mjs]
      sdk: {profiles: [mcp.client.ts]}
```

2. Set `config` to the absolute configuration path and `target` to the SDK target.
   Choose a launch method.

   - **Managed launch**. Run
     `aw run --config "$config" --agent "$target"`. AW launches the application
     in `required` mode, owns the preload files and process group, and deletes
     preload files on exit. If the process exits without confirming SDK drain,
     `aw run` reports `source_cleanup_unconfirmed` and exits nonzero.
   - **Direct launch**. Set `directory` to the absolute path of a new private directory.
     Run [`aw instance exec --config "$config" --agent "$target" --directory "$directory"`](../../../../user-guide/en/aw/cli-reference.md#aw-instance-exec).
     The application keeps the supervised PID. The SDK connects automatically.
     AW does not check readiness or cleanup receipts. Remove the directory after the application exits.
   - **Application-owned startup (`aw instance setup`)**: Set `directory` to an
     absolute private directory and generate bootstrap entries:

```bash
aw instance setup --config "$config" --agent "$target" --directory "$directory"
```

   Apply the returned `environment` entries to the application startup
   environment (Python chains existing `sitecustomize`; Node.js keeps existing
   `NODE_OPTIONS`; the preload consumes its bootstrap variables before
   application work begins). After the application starts, run
   `aw connect --config "$config" --sdk-pid APPLICATION_PID` to attach and note
   the returned `application_id`. When idle, run
   `aw disconnect --config "$config" --sdk-instance APPLICATION_ID` to detach.
   After the application exits, delete the files listed by `setup`.

   In Node.js, a failed automatic Scope release preserves the synchronous
   or asynchronous call result, exception or cancellation. A Worker can
   finish cleanup after an asynchronous call returns. The preload preserves
   the application exit status. To confirm cleanup before exit, await
   `preloadedProfileSource.teardown()` from `@anolisa/aw-sdk/profile-preload`.
   Handle `source_cleanup_unconfirmed` separately from the call result.

3. If you need to inspect or pass the Descriptor directly, run
   `aw config descriptor --config "$config" --agent "$target"` and install the
   file with mode `0400`. Whenever you change the configuration or bundled
   profile version, re-run `aw instance setup` into a fresh private directory.

### Builtin profile behavior and limits

- **Fingerprint verification**: AW checks both package version and method
  fingerprint before admitting a call. Python fingerprints depend on interpreter
  bytecode. Node.js pins the ESM export; CommonJS loads a different
  implementation and fails fingerprint verification.
- **Arguments and blocking**: Both SDKs accept calls without `arguments`, check
  them as `{}`, and keep them omitted unless `tool.before` supplies a
  replacement. Python accepts positional and keyword arguments. Policy can block
  calls before they reach the MCP server.
- **Result replacement and withholding**: A `tool.after` result filter replaces
  the first content item's `text` in the MCP result. Additional items,
  structured content, and metadata are outside filter scope. With
  `on_error: withhold_result`, filter failure or missing `text` withholds
  delivery. With `on_error: report`, observation and replacement steps still
  receive a `tool.after` event for missing `text`, and the caller receives the
  original result. When multiple tools share a Scope, actions follow the
  selectors matching each call; against an older Service that omits selectors,
  the SDK applies the strictest result rule in the Scope. Standard output stays
  reserved for MCP protocol traffic. See
  [tool policy configuration](../../../../user-guide/en/aw/configuration.md).
- **Python process boundary**: Python runs its SDK loop in a daemon thread and
  uses a process Scope outside an explicit
  `async with preloaded_profile_source.request()` context. Do not call an
  inherited profile from a forked child; it raises
  `source_inherited_across_fork`.

## Custom function fingerprints

Use a custom instrumentation profile when you want to guard an application
function outside the builtin MCP profiles.

> [!WARNING]
> Pass only trusted profiles to `probe()` when calling the SDK directly, because
> `verify()` executes custom module initializers.

1. Start from the
   [profile schema](../../../../../src/aw/crates/aw-contracts/schemas/instrumentation-profile-v1alpha1.schema.json)
   and the
   [Python MCP profile](../../../../../src/aw/crates/aw-contracts/src/instrumentation/builtin/mcp.client.python.json).
   Set `origin` to `custom`, choose an application-specific ID, declare a
   compatible `package.versions` range, and map `module`, `qualname`, `call`,
   and `fields`.
2. In the exact deployed package and interpreter environment, compute each
   target's `code_sha256`, write it into the profile JSON, then hash the
   finished profile file for `sdk.profile_files`:

```sh
python -c 'from app.tools import run; from aw_sdk.profile_source import function_code_sha256; print(function_code_sha256(run))'
node --input-type=module -e 'import {run} from "app-tools"; import {functionCodeSha256} from "@anolisa/aw-sdk/profile-source"; console.log(functionCodeSha256(run))'
sha256sum /opt/app/profiles/tools.json
```

   Python hashes AW's versioned encoding of the unwrapped code object (match the
   application's Python version and optimization flags). Node hashes the trimmed
   UTF-8 output of `Function.prototype.toString` with CRLF normalized to LF
   (use the same package export as the application).

3. Reference the file path and SHA-256 digest in
   [`sdk.profile_files`](../../../../user-guide/en/aw/configuration.md#pin-application-tool-functions),
   then launch with `aw run`, `aw instance exec`, or `aw instance setup` as shown above.
4. Trigger a denied call through the application entrypoint and verify that the
   wrapped tool produces no side effects.

For a runnable Node starter, copy
[custom-profile.mjs](../../../../../src/aw/sdk/typescript/examples/custom-profile.mjs)
into an application directory with the AW SDK installed, adjust the package,
version, and argument mapping (the starter assumes `app-tools@1.0.0` exporting
synchronous `run(input)`), and run `node custom-profile.mjs && sha256sum tools.json`
in a directory without an existing `tools.json`.

### Mark synchronous profile tools

Thread marking is off by default. To enable it, pass both options to
`ProfileSource.probe()`. Use `thread_carrier` and `session_epoch` in Python,
or `threadCarrier` and `sessionEpoch` in TypeScript. The host owns the
`SessionCarrier` or [`TidCarrier`](../providers/sec-core.md#attribute-custom-sdk-tools)
and keeps it available until all calls finish. Supply the dispatch epoch as
a nonblank string or a synchronous function that returns it for the admitted session ID.

The SDK marks the calling thread only during an admitted `call: "sync"` tool
and restores the previous marker when the tool returns or throws. Denied calls,
`native_fallback`, `async`, `sync_iter`, and `async_iter` skip epoch lookup and publication.
Return a completed result. A marked call that returns an awaitable, a Promise,
or an iterator fails after execution. If an error has `tool_executed` (Python)
or `toolExecuted` (TypeScript) set to true, do not retry the tool.

### Verification lifecycle and edge cases

Python limits the time a synchronous Profile call waits for its event loop.
Node.js limits the wait for each Profile Worker reply. Cancelling an
asynchronous call ends the wait. The Worker keeps the Scope until the
cancelled RPC drains. A missing reply can cause `source_unavailable`.
Check the execution marker before you retry.

With `native_fallback`, a local timeout for an admitted post-call
observation preserves the available result for the default `$aw.observe`
step and for configured `best_effort` steps. All affected steps must use
`on_error: report` and have no control effects.
The SDK still propagates explicit Hook errors and cancellation. It withholds
a protected result until the required checks succeed.

Check `ProfileSource.last_bridge_code` in Python or `ProfileSource.lastBridgeCode`
in Node.js. The value starts as `None` or `undefined`. It becomes
`source_unavailable` when the SDK returns a result after this timeout.
The value covers all concurrent calls on the Profile. A later success
leaves it unchanged.

- **Fixed phase order**: Both SDKs run `probe()` (check declarations and loaded
  targets) -> `install()` (install import hooks) -> `verify()` (run custom
  module initializers and check fingerprints/wrappers; builtin targets still
  load on demand) -> `activate()` (recheck installed bindings before
  registration). Any mismatch stops startup.
- **Deployment digest binding**: The CLI reads each pinned file once per
  compilation for both the Descriptor digest and SDK startup payload. The
  Service rechecks those files on every admission and cooperative reattachment.
  Upgrade the Service and SDK together before deploying custom profiles.
  Unrelated policy edits can keep the same binding, but if you change a wrapped
  function or see `source_profile_binding_mismatch`, update both hashes,
  regenerate setup files, and restart the application.
- **Required-mode startup gate**: If a Descriptor binds any custom profile in
  `required` mode, defer wrapped calls until activation finishes. Earlier calls
  (including from module initializers) fail immediately with
  `source_unavailable`. Code that bypasses wrappers can still cause side effects
  during import. Direct SDK `probe()` calls and `native_fallback` keep their
  existing startup behavior.
- **Python script imports**: For a Python script, preload temporarily adds the
  script directory so sibling modules resolve during `verify()`, unless Python
  safe-path mode is active.
- **Node ESM, CommonJS, and export stability**: Node checks the `import`
  entrypoint first and checks a separate `require` build when loaded (it must
  match the same pin). Install the SDK before loading callers. Local calls
  inside the defining module, previously saved function references, or replacing
  a nested ESM export owner (such as reassigning `tools` for `tools.run`) can
  bypass wrappers until restart; cyclic imports must defer calls until the
  wrapper is ready. If `require()` cannot guard a raw export (or an import-only
  CommonJS export lacks a verified wrapper), load/startup fails—switch that
  target to ESM `import`. With the public SDK, pass the original file bytes to
  `probe()` and pass `descriptorFile` and `configFile` to `activate()`.

## Deployment Descriptor

For resident framework applications, compile a config-bound Descriptor at
deployment so initialization skips YAML parsing and `aw` subprocess startup.

> [!IMPORTANT]
> - Keep the Descriptor, `aw.yaml`, and their immediate parent directories owned
>   by the application user with no group/world write permission, using plain
>   files (no symlinks, no `..`, max 4 MiB, 1 hard link, no special mode bits).
> - Supported filesystems for Descriptor loading: `ext2/3/4`, `XFS`, `Btrfs`,
>   `tmpfs`, and `OverlayFS`. On other filesystems, omit `descriptorFile` and
>   use offline CLI loading. Avoid extended POSIX ACLs so Python, CLI, and Node
>   behave identically (Node allows read-only ACLs whose effective mask passes
>   the mode check; Python and CLI reject extended ACLs on the file or parent).
> - If a `claude-resident-hooks` Descriptor contains a nonempty
>   `allow_plaintext_http_hosts` list, install it with all write bits cleared
>   (for example, mode `0400`).

1. Compile the Descriptor into a staging file using the exact AW build and
   configuration file the application and Service will use, check the exit code,
   and install the Descriptor together with `aw.yaml`:

```bash
umask 077
aw config descriptor --config /absolute/aw.yaml --agent sdk \
  --profile qoder-public-hooks > /absolute/aw-sdk.json
```

2. Start the application natively with both absolute paths (`configFile` and
   `descriptorFile`) so it installs native Hooks and publishes its SDK listener:

```javascript
const aw = await createQoderBridge({
  configFile: "/absolute/aw.yaml",
  descriptorFile: "/absolute/aw-sdk.json",
  query,
});
```

3. After the application and external Provider backends are ready, attach by PID
   under the same Linux user:

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

4. Verify that `aw connect` prints `completed`. With `daemon.startup: on_demand`,
   the command starts or reuses AW and confirms Ready without launching the
   Agent or injecting into arbitrary PIDs.

| Target framework | `--profile` (common examples) | SDK entrypoint |
| --- | --- | --- |
| Qoder SDK | `qoder-public-hooks` | `createQoderBridge(..., descriptorFile)` (`@anolisa/aw-sdk-qoder`) |
| Codex 0.166.0 gateway | `codex-gateway-hooks` | [Cooperative worker](../agents/codex.md#attach-after-app-server-initialization) (`@anolisa/aw-sdk/codex-worker`) |
| DeepSeek Harness | `deepseek-cordis-hooks` | `createDeepSeekBridge({ configFile, descriptorFile })` |
| Pi SDK | `pi-worker-hooks` | `runPiWorker({ ..., descriptorFile })` (`@anolisa/aw-sdk-pi`) |
| QwenPaw | `qwenpaw-installed-native-hooks` | `QwenPawPlugin.from_config(..., descriptor_file=...)` (`anolisa-aw-sdk-qwenpaw`) |
| Claude SDK | `claude-resident-hooks` | `ResidentClaude.from_config(..., descriptor_file=...)` (`anolisa-aw-sdk-claude`) |

Run `aw config descriptor --help` for all 17 built-in profiles (including `application-hooks` and interactive approval profiles). `--profile` is optional only for targets that already declare `sdk.profiles` or `sdk.profile_files`; it is required for all other targets.

### Descriptor validation and lifecycle rules

- **Strict validation on startup**: SDK loading checks schema version, profile,
  optional target, and the SHA-256 digest of the raw configuration bytes. When
  `descriptorFile` or `descriptor_file` is passed, a missing, malformed,
  mismatched, or stale Descriptor causes initialization to fail (even after a
  whitespace-only edit to `aw.yaml`). To use offline `config show` loading
  instead, omit the descriptor option and restart with `aw` available.
- **Contract boundary**: A profile version names the Hook contract, not the
  native package version. Compilation applies capability admission and records
  target, profile, socket, input boundary, and availability without starting
  Service, Providers, or the Agent. QwenPaw requires service availability. Qoder
  keeps the caller's availability choice (default `native_fallback`); if the
  Descriptor requires protection, pass `availability: "required"` explicitly or
  startup fails before listening.
- **Trust and updates**: The digest detects mismatched configurations; it does
  not authenticate the publisher. The Service remains the authority for policy
  admission and execution. When wiring changes, drain the application, deploy
  the new matched pair, and restart. To revert to offline CLI loading, omit
  `descriptorFile` / `descriptor_file` and restart with the matching `aw`
  executable on `PATH`.

## Framework-free integration

For Linux file tools and child process attribution, see
[custom SDK tool attribution](../providers/sec-core.md#attribute-custom-sdk-tools).

1. Configure an `adapter: sdk` target in `aw.yaml` (the application starts
   itself; `aw run` does not launch a plain `adapter: sdk` target without
   profiles):

```yaml
agents:
  app:
    adapter: sdk
    argv: [/usr/bin/env, python3, /absolute/path/to/agent.py]
```

2. Start AW Service with the private state directory matching `aw.yaml`, and
   export the printed semantic endpoint (`io.sock`) as `AW_SOCKET`. Use
   `aw.sock` for CLI management; Deployment Descriptors choose `io.sock`
   automatically.

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

3. Install the core SDK package and instrument input and tool methods with
   `LanguageSource` (`@anolisa/aw-sdk/sources` or `aw_sdk.sources`).

**Node.js / TypeScript (`@anolisa/aw-sdk/sources`)**:

```javascript
import { LanguageSource, SourceDenied } from "@anolisa/aw-sdk/sources";

class CustomAgent {
  async ask(prompt) { return this.echo({ text: prompt }); }
  async echo({ text }) { return `echo:${text}`; }
}

const agent = new CustomAgent();
const source = LanguageSource.create({
  endpoint: process.env.AW_SOCKET,
  target: "app",
  availability: "required",
});

try {
  await source.connect();
  await source.withSession({ sessionId: "example-js-agent" }, async (session) => {
    session.instrument(agent, {
      inputMethods: ["ask"],
      toolMethods: { echo: "echo" },
    });
    try {
      console.log(await agent.ask("hello"));
    } catch (error) {
      if (error instanceof SourceDenied) console.log(`AW denied ${error.event}`);
      else throw error;
    }
  });
} finally {
  await source.close();
}
```

**Python (`aw_sdk.sources`)**:

```python
import asyncio
import os
from aw_sdk.sources import LanguageSource, SourceDenied


class CustomAgent:
    async def ask(self, prompt: str) -> str:
        return await self.echo(text=prompt)

    async def echo(self, *, text: str) -> str:
        return f"echo:{text}"


async def main() -> None:
    agent = CustomAgent()
    async with LanguageSource.create(
        endpoint=os.environ["AW_SOCKET"],
        target="app",
        availability="required",
    ) as source:
        async with source.session(session_id="example-python-agent") as session:
            session.instrument(
                agent,
                input_methods=["ask"],
                tool_methods={"echo": "echo"},
            )
            try:
                print(await agent.ask("hello"))
            except SourceDenied as denied:
                print(f"AW denied {denied.event}")


asyncio.run(main())
```

### Source Runtime behavioral contract

- **Source and session scope**: `LanguageSource.create(...)` builds canonical
  `aw-hook-source/v1` capabilities (`availability`: `required` or
  `native_fallback`). Open one session per request (`source.withSession(...)` /
  `source.session(...)` in TypeScript; `async with source.session(...)` in
  Python), owning one `Admission` and immutable `Task`. Narrowing session events
  cannot skip admitted Task routes (`source_route_coverage_incomplete`).
- **Approval events**. When you supply `onApprovalRequested` (TypeScript) or
  `on_approval_requested` (Python), `LanguageSource.create` adds
  `permission.request` if you omit `events` or pass the default set
  (`input.submit`, `tool.before`, `tool.after`) in any order. For other event
  sets, include `permission.request` explicitly to handle native prompts.
- **Compaction observation**: Include `compact.before` in the Source events and
  configure an `observe` step with `on_error: report`. After selecting content
  and before the first fold or summary, call
  `await session.compactBefore("automatic")` (TypeScript) or
  `await session.compact_before("automatic")` (Python), using `manual` or
  `unknown` when appropriate. Each call generates an ID by default; if delivery
  may repeat, pass a stable `id` (TypeScript) or `operation_id` (Python). The
  call waits within the event budget and has no veto; catch delivery errors at
  the callback boundary so compaction continues. The
  [Provider event](../providers/protocol.md) carries attempt metadata and an
  empty `native` object. To share an authorized snapshot before mutating
  history, enable `include_compaction_context: true` on the Provider binding and
  pass `context={"scope": "history", "messages": history}` (Python) or
  `{context: {scope: "history", messages: history}}` (TypeScript); use `selected`
  for a subset. Later cancellation or failure can still leave history unchanged.
- **Wrapping and input snapshots**: Wrap callables or patch methods with
  `wrapInput`, `wrapTool`, `wrapInputStream`/`wrapToolStream`, and `instrument`
  (TypeScript), or `wrap_input`, `wrap_tool`, and `instrument` (Python). Blocked
  `input.submit` and `tool.before` calls raise `SourceDenied` before native
  execution. Wrappers deep-copy plain JSON arguments before admission and pass
  those copies to both extractors and native execution (including the first
  stream read). For class instances or custom arguments, provide `snapshotArg`
  (TypeScript) or `snapshot_arg` (Python) returning an independent copy of all
  mutable inputs (for example, `snapshotArg: req => new RequestData(req.text)`).
  Binary inputs such as TypeScript `Uint8Array` and Python `bytes` also require
  a snapshot (e.g. `lambda v: memoryview(v).tobytes()` in Python). Use
  `extractInput` or `extract_input` for a lossless JSON projection.
  Omitting the snapshot callback or returning the original object raises
  `source_input_snapshot_required`. Only empty built-in Python `bytes` may
  reuse the original object. Configure the snapshot callback per method in
  `toolMethods`/`tool_methods` (Python also accepts a default `snapshot_arg` on
  `instrument`). Custom extractors must read the copied arguments and include
  every field required by policy; the SDK rechecks that projection before
  dispatch.
- **Tool execution context**. To identify the tool at a nested operation, call
  `current_execution_context()` from `aw_sdk.sources` (Python) or
  `currentExecutionContext()` from `@anolisa/aw-sdk/sources` (Node.js).
  The read-only `ExecutionContext` contains `task_id`, `session_id`, `call_id`
  and `tool_name` in Python and `taskId`, `sessionId`, `callId` and `toolName`
  in Node.js. The task ID identifies the admitted child Scope. Use these
  fields for correlation only. The SDK sets the context during a wrapped
  native call and each SDK-managed stream operation. For `ProfileSource`
  tools, the context uses the session and call IDs selected for the Hook.
  If a mapped ID changes during admission, the SDK rejects the changed
  call before native execution. A nested synchronous operation can use
  the session ID to select a [carrier binding](../providers/sec-core.md#attribute-custom-sdk-tools)
  that the host already owns. Keep the acknowledged Task and session epoch
  for that binding in the host. Nested calls restore
  the caller's context. Denied calls publish no identity. During native
  fallback, outside a call, or in work that resumes after its operation
  ends, the getter returns `None` (Python) or `undefined` (Node.js).
- **Streams and result collection**: In TypeScript, use `wrapInputStream`,
  `wrapToolStream`, or `{ stream: true }` for generators or factories that need
  SDK-managed cleanup or result collection. With implicit detection, async
  generators return an iterator and factories return a Promise;
  `await wrapped(...args)` handles both. When `tool.after` is admitted, the SDK
  collects up to `maxStreamItems` / `max_stream_items` items and passes them to
  `extractResult` / `extract_result` (copying plain JSON chunks before
  yielding). Before-only and native-fallback Tasks pass native results and
  chunks straight through. Extraction, normalization, or collection errors carry
  `toolExecuted` / `tool_executed`.
- **Event loop responsiveness**: Synchronous callables run on the event-loop
  thread. Use `async` callables or offload blocking work (such as
  `asyncio.to_thread`) so cancellation, concurrent sessions, and close timeouts
  stay responsive.
- **Drain and close**: Session close stops active streams and waits for
  in-flight checks, admitted calls, and `tool.after` observations before
  restoring patched methods and releasing the Task. Python cancels pending
  native reads. In Node, pass `session.signal` to blocking reads (or combine with
  a caller signal via `AbortSignal.any` and return it from `extractSignal`;
  direct `AbortSignal` arguments stay uncopied by reference). If drain exceeds
  the close timeout (default: session timeout; override with `{ timeoutMs }` /
  `timeout_ms`), explicit close raises `source_close_pending` and keeps patches and
  the Task intact. Unblock the work and retry close (including `source.close()`
  if the source owns the Instance); retries also surface native cleanup failures
  that occurred between attempts. Once `source.close()` starts, existing
  sessions close concurrently and new sessions fail with `source_closed`.
- **Automatic close**. Python `async with` on a source or session and TypeScript
  `source.withSession()` preserve the return value, exception, or cancellation
  if cleanup fails. Check `source.last_cleanup_code` or `source.lastCleanupCode`
  for the latest automatic close failure. It holds the AW error code or
  `source_cleanup_unconfirmed`. A later success leaves this history intact.
  Keep the session and call `await session.close()` to check that session.
  If restoring a method failed, retire the affected object.
- **Single-session instrumentation**: Only one active `SourceSession` can
  instrument a given method on an object instance (`source_already_instrumented`).
  For concurrent sessions, use per-request objects or wrap functions directly.

### Rewrites and fault withholding (`replace_input`, `replace_result`, `withhold_result`)

Opt in per `LanguageSource` so existing observe/block callers stay unchanged:

- **Enable opt-in flags**: Pass `replaceInput: true`, `replaceResult: true`,
  and/or `withholdResult: true` (TypeScript) or `replace_input=True`,
  `replace_result=True`, `withhold_result=True` (Python) to
  `LanguageSource.create(...)`. Route confirmation rejects any policy step that
  requires an undeclared effect or failure action. Each event must declare
  `ask` for an approval step and `block` for `on_error: block`. The SDK
  accepts only `report`, `block` and `withhold_result` for `on_error`.
  If the route omits `on_error`, the SDK assumes `report`.
- **`replace_input`**: When `tool.before` returns approved revised arguments,
  `wrapTool` / `wrap_tool` rebuilds plain JSON object/dict arguments (or calls
  `applyInput` / `apply_input` for custom shapes) and re-verifies the projection
  before execution. Unsupported shapes fail closed with
  `source_input_replace_unsupported`.
- **`replace_result`, `withhold_result`, and strict output isolation**:
  `wrapTool` / `wrap_tool` replaces strings and plain structured text envelopes
  (or calls `applyResult` / `apply_result`); unsupported shapes raise
  `source_result_replace_unsupported`. On strict-after routes (`replace_result`
  or `on_error: withhold_result`):
  - Without `extractResult` / `extract_result`, the SDK accepts only strict
    plain JSON values (dense arrays with no extra/non-enumerable/symbol/accessor
    properties, and plain objects with enumerable string data properties; a
    top-level `undefined` from a non-streaming TypeScript tool stays `undefined`
    on delivery and projects as `null` in the audited payload, while nested or
    stream `undefined` is rejected) and delivers a detached copy of the **exact
    audited JSON value**. Opaque types, sparse arrays, decorated arrays, and
    unbuffered iterators fail closed (`source_result_isolation_required` or
    `source_stream_withhold_requires_buffering`).
  - With `extractResult` / `extract_result`, AW evaluates the extractor once on
    an isolated copy and audits the normalized JSON projection. Non-streaming
    strict routes still reject opaque objects unless you also provide
    `snapshotResult` / `snapshot_result` to detach the native value.
  - Under `on_error: withhold_result`, a failed required `tool.after` check
    raises `SourceResultWithheld` (`toolExecuted` / `tool_executed = true`) and
    never returns unchecked output. Under `on_error: report`, audited
    recoverable Provider faults allow the checked original result through, while
    Scope, RPC, cancellation, and audit faults remain fail-closed.
- **Buffered streaming and byte budget**: Unbuffered streams cannot recall
  already-yielded chunks, so strict-after routes reject them before starting the
  generator (`source_stream_withhold_requires_buffering`). Set
  `bufferStream: true` / `buffer_stream=True` to buffer strict plain JSON chunk
  snapshots up to both `maxStreamItems` / `max_stream_items` and
  `maxStreamBytes` / `max_stream_bytes` (default `1048576` bytes, metered in
  compact UTF-8 JSON; wire RPC frames may be larger when ASCII escapes apply).
  This byte budget applies only to buffered streams, rejects opaque custom types
  (`source_result_isolation_required`) even with `extractResult` /
  `snapshotResult`, and covers both the chunk array (including `[]` at 2 bytes)
  and the single-evaluated audited `tool.after` payload. Overflow or withholding
  closes the iterator and yields zero chunks.

Complete runnable examples:
[TypeScript Source example](../../../../../src/aw/sdk/typescript/examples/language-source.mjs),
[Python Source example](../../../../../src/aw/sdk/python/examples/language_source.py),
and low-level `task.emit` examples
([TypeScript](../../../../../src/aw/sdk/typescript/examples/application.mjs),
[Python](../../../../../src/aw/sdk/python/examples/application.py)). For exact
`aw-hook-source/v1` wire fields and effects, see the
[semantic ingress contract](../../../../../src/aw/docs/design/en/runtime/native-sdk.md#shared-semantic-ingress).
For Python framework adapters, see the [Python SDK guide](python-sdk.md).

### Check each model send

1. Use matching SDK and Service builds, and include `model.before_request` in
   the `events` passed to `LanguageSource.create`.
2. For mandatory enforcement, set `availability` to `required` and bind a
   blocking policy such as the
   [`admission: enforce` example](../../../../../providers/model-policy/README.md).
   In a full `aw/v1alpha1` config, include `block` in step `effects` and set
   `on_error: block` on every mandatory check (an observe-only step or
   `on_error: report` recoverable failure can still return `checked` and
   `continue`).
3. Keep one unique request ID per logical inference within a session, number
   attempts starting from `1`, recheck the effective model on fallback, and
   supply `turn_id` / `turnId` only when known.
4. Check the final serialized body after all edits, keeping the same immutable
   bytes (Python) or UTF-8 JSON string (TypeScript) through the send:

```python
result = await session.before_model_request(
    request_id=request_id, attempt=attempt, model=model, api="responses", body=body
)
if result["coverage"] == "checked" and result["decision"] == "continue":
    await send(body)
```

```typescript
const result = await session.beforeModelRequest({
  requestId, attempt, model, api: "responses", body, signal,
});
signal?.throwIfAborted();
if (result.coverage === "checked" && result.decision === "continue") {
  await send(body, signal);
}
```

5. Treat any denial as terminal for that attempt. Disable transparent retries
   and redirects below the check, or place the check inside their dispatch loop.

The SDK hashes the body locally with SHA-256 and sends only
[model metadata](../providers/protocol.md#model-sends-and-context-compaction) to
AW. Generic function profiles cannot infer this send boundary from a request
object; built-in Agent adapters require separate verification.

## Publish a direct thread identity on Linux

Use this optional SDK writer when a trusted host supplies the original dispatch
identity and the reader supports the layout below. Agree on this layout before
deployment. The existing [registry-backed carrier](../providers/sec-core.md)
uses a separate 16-byte record.

1. Give each process instance a fresh, zeroed, writable `BPF_F_MMAPABLE`
   array with 1,024 entries, a 32-bit key and a 1,024-byte value. Delegate only
   that descriptor. For tests, use a private 0600 file of the same total size.
2. In Python, import `SessionWriter` from `aw_sdk.session_writer` and call
   `writer = SessionWriter(fd)`. In Node.js, [build the native addon](../providers/sec-core.md),
   import `createSessionWriter` from `@anolisa/aw-sdk/tid-carrier` and call
   `const writer = createSessionWriter(fd)` in the worker. You can close the
   original descriptor after construction.
3. Use one host callback per writer. Before each nonempty write, check the
   SDK instance and the original session and epoch against the current
   authorization. On mismatch, reject the call and leave the table intact.
   The writer only stores the supplied identity. On the executing thread, publish
   the SDK instance ID, session ID and original epoch as a Python tuple or a
   JavaScript object with `instanceId`, `sessionId` and `sessionEpoch`.
   Require `true` before tool entry. Restore the previous identity in a
   `finally` block. Clear the outermost call with `None` or `null`.
   Retire the worker on a failed restore. After all calls finish, call
   `writer.close()`.

The reader selects the table by verified process instance. At index
`local_tid % 1024`, read two native-endian 64-bit words followed by three
zero-padded UTF-8 fields in the order above. The fields occupy 256, 512 and
240 bytes. The writer rejects embedded NULs and oversized fields. A busy
entry rejects a competing writer.

Read the sequence at offset 8 with acquire ordering. Copy the owner at offset
0 and the fields at offset 16. Order these reads before the second sequence
read. Require equal even sequences, owner `(local_tgid << 32) | local_tid`,
and three nonempty fields. Use IDs in the writer's PID namespace. Check
the identity and epoch against active policy before allowing access. A table
entry reports execution identity only. The host supplies the policy and reader.

### Publish an AgentSight v3 digest

Use this optional writer from the source checkout to test the candidate ABI
on Linux x86_64. The published 0.3.1 SDKs lack this writer. The host supplies
one unique key per session lifetime to both policy submission and tool dispatch.
Keep the original key on queued work. Use a new key when a session is recreated.

#### Select the carrier at deployment

Initialize once in each Python worker process and each Node.js Worker before
tool dispatch. Use an acknowledged `task` or supply its AW root instance ID.
If you supply both, the IDs must match. Choose the entry point for your host.

| Host | Call | Disabled result |
| --- | --- | --- |
| Python SDK | `aw_sdk.deployment.open_optional_session_carrier(task=task)` | `None` |
| QwenPaw | `aw_sdk_qwenpaw.open_optional_sight_carrier(task=task)` | `None` |
| Node.js | `openOptionalSightSessionWriterSync({ task })` from `@anolisa/aw-sdk/tid-carrier` | `null` |

An explicit boolean `enabled` takes precedence. Otherwise, an explicit socket
path, peer UID, timeout, registration ID, instance key, FD or handoff enables
Sight. Node.js ignores `undefined` options. With only identity settings or no
options, set `AW_SIGHT_CARRIER_ENABLED=1` to enable Sight. An unset flag or
`0` skips native loading, connection and mapping. Other flag values fail
when the factory reads the flag.

Use a trusted environment. Explicit arguments override environment values.
For socket delivery, set `AW_SIGHT_CARRIER_PEER_UID` and optionally
`AW_SIGHT_CARRIER_SOCKET`. Use `AW_SIGHT_CARRIER_AW_INSTANCE_ID` for the
AW root. Use `AW_SIGHT_CARRIER_REGISTRATION_ID` and
`AW_SIGHT_CARRIER_INSTANCE_KEY` to check the sender's UUIDs.
For a launcher FD, supply `fd`, `handoff` and
the expected registration ID. Omit socket options. Follow the delivery and
readiness checks below.

For each admitted Task, call `carrier.bind_session(task, session_key)` in
Python or `writer.bindSession(task, sessionKey)` in Node.js. Run the tool
with `await binding.run(operation)`. For a direct Python pool submission,
run `binding.run_sync` on the executing thread. Use `carrier.capture` inside
the tool for a deferred synchronous callback.

For the QwenPaw plugin, pass `tid_carrier=carrier` to `QwenPawPlugin`.
Keep `carrier.request(session_id, session_key)` open through reply consumption.
QwenPaw keeps the last marker during stream close and suspended tool cleanup.

For normal shutdown, stop dispatch and wait for all calls to finish. Close
each binding with `binding.close()`, then call `carrier.close()` in Python or
`writer.close()` in Node.js. A busy writer reports `tid_carrier_busy`.
Wait for pending work before you retry close. To revoke one binding early,
close that binding. Subsequent protected entries fail with
`tid_carrier_session_unacknowledged`. Other bindings can continue.

If Python reports `tid_carrier_cleanup_timeout`, all bindings on that
carrier reject new calls and normal tool resumption with
`tid_carrier_cleanup_fenced`. Let cleanup finish. Close the carrier
and create a new one before you dispatch more tools.

#### Receive a map directly at worker startup

Call the optional SDK client once in the worker that writes the table, before
tool dispatch. For Node.js, rebuild the [native addon](../providers/sec-core.md).
Get the listener UID (`peer_uid` or `peerUid`) from trusted deployment settings.
Use the admitted AW instance ID (`aw_id` or `awId`) for local task checks.

```python
from aw_sdk.sight_session_writer import SightSessionWriter

writer = SightSessionWriter.connect(peer_uid=peer_uid, aw_instance_id=aw_id)
```

```js
import { connectSightSessionWriterSync } from "@anolisa/aw-sdk/tid-carrier";

const writer = connectSightSessionWriterSync({ peerUid, awInstanceId: awId });
```

The client uses the first configured path in this order. Use a trusted
environment and protect the endpoint and its parent directory against replacement.

1. An explicit absolute path (the first Python argument or Node.js `socketPath`).
2. The `AW_SIGHT_CARRIER_SOCKET` environment variable.
3. `/run/agent-sec-core/carrier.sock`.

The worker connects with `AF_UNIX/SOCK_SEQPACKET` and checks the listener UID.
The sender must authenticate the connecting process, verify its assignment and
check the map ID and array layout before transfer. Send one `SCM_RIGHTS` FD with
`[3, 1024, 64, status]` in one packet of at most 4096 UTF-8 JSON bytes.
The worker needs shared write access to the map. It can run without access to
`/proc/self/fdinfo` or `bpf()`.

The SDK requires `status.carrier_abi = 3` and nonzero UUIDs for
`status.registration_id` and `status.instance_key`. The sender supplies both
values from the runtime registration. If the host has an independent record,
pass either or both expected values as `registration_id` and `instance_key`
(Python) or `registrationId` and `instanceKey` (Node.js). A mismatch stops delivery.

After a successful mapping, the SDK sends `{registration_id, carrier_abi: 3}`
on the same connection. It closes the socket and received FD. The receive
timeout defaults to 1000 ms and accepts 1–60000 ms.

On failure, keep protected work paused. The sender must verify the receipt.
Wait for policy and coverage confirmation before using the writer as in
steps 3–4 below.

#### Use a descriptor from a trusted launcher

1. Have the trusted launcher verify the recipient, PID namespace, instance,
   map ID and array shape. Require a writable `BPF_F_MMAPABLE` array with
   a 32-bit key and 1,024 entries of 64 bytes. Transfer the close-on-exec FD
   and `[3, 1024, 64, status]` through a private channel. Require
   `status.carrier_abi = 3`. The worker only needs shared read/write mapping
   access. A v2 handoff fails even when the array has the same size.
2. Get the expected AgentSight registration UUID and AW instance ID from
   trusted registration data. The writer checks `status.registration_id`
   against the expected UUID. Keep it separate from `status.instance_key`
   and the AW instance ID. In Python, import `SightSessionWriter` from
   `aw_sdk.sight_session_writer`. In Node.js, rebuild the
   [native addon](../providers/sec-core.md) and import
   `createSightSessionWriter` from `@anolisa/aw-sdk/tid-carrier`.

   ```python
   writer = SightSessionWriter(
       fd, handoff, registration_id=registration_id, aw_instance_id=aw_id
   )
   ```

   ```js
   const writer = createSightSessionWriter(fd, handoff, {
     registrationId, awInstanceId: awId,
   });
   ```

3. Close the borrowed FD after construction. Acknowledge delivery only after
   successful mapping. Wait for the matching authorization to take effect.
   Use the acknowledged SDK task and original key to run a synchronous tool
   on its execution thread.

   ```python
   result = writer.run_tool_sync(task, session_key, operation)
   ```

   ```js
   const result = writer.runToolSync(task, sessionKey, operation);
   ```

4. Check that the nested call restores its caller's marker and the outermost
   call clears the row. Retire the worker on a failed restore. Drain calls
   and close the writer with `writer.close()`.

The writer accepts a nonblank UTF-8 key of up to 256 bytes without control
characters. It hashes `agentsight/session-carrier/v3`, one NUL byte and the
exact UTF-8 key with SHA-256. The digest for `a` is
`5dacff4e83e89fd25a28950a1d0264079d74fb55b466e48631571c805a7e0525`.
For layout tests only, `test_file=True` or `testFile: true` accepts a private
0600 file of 65,536 bytes. This file provides no enforcement.

Hosts that manage publication and restoration can call the writer directly
with Python `SessionKeyIdentity(aw_id, session_key)` from the writer module
or JavaScript `{ instanceId: awId, sessionKey }`. Clear with `None` or `null`.
Require a successful write before each operation. The writer rejects a
collision and any change of publication mode while the thread is marked.
The host owns policy readiness and propagation to each execution thread.

## Install and connect

1. Install the core candidate tarball and only the optional framework adapter
   tarball your application uses:

```bash
npm install /absolute/artifacts/anolisa-aw-sdk-0.3.2.tgz
# Optional framework adapters (install only when needed):
npm install /absolute/artifacts/anolisa-aw-sdk-qoder-0.3.2.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-pi-0.3.2.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-deepseek-harness-0.3.2.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-openclaw-0.3.2.tgz
```

2. Configure an absolute private state directory and socket path owned by the
   application user, and start the Service independently under that same user:

```bash
aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state
```

   The SDK never starts a Service or an Agent. Use `native_fallback` only
   if the target has no required events. An enabled event that applies to the
   target is required if it has `required: true` or any applicable step has
   `assurance: enforce`. Explicit Provider denials still apply.

3. For explicit Qoder lifecycle control (see `examples/qoder.mjs` inside
   `@anolisa/aw-sdk-qoder` for the bridge path):
   - Construct `Instance` with an explicit `endpoint`, `target`, and
     `availability`. Use `qoderProfile`, `qoderCapabilities(inputEnabled, sessionStartEnabled)`,
     and `qoderInstallRoutes(routes, inputEnabled, sessionStartEnabled)` with
     consistent startup flags. Confirm only routes that the application wires in
     `install(routes)` (called on registration and on each Task policy snapshot).
   - Pass your native options to `qoderOptions(task, options)`, create the
     native Query, and immediately call `bind(query)`. For a `WarmQuery`, create
     an `Admission` per entry, pass it to `qoderOptions` before startup, and
     bind the Query on consumption. Pass `cwd` and copied `environment` in the
     Task or `Admission` options when they differ from application defaults.
   - Give every Query its own Task. Close the Query before closing its Task, and
     close `Instance` on shutdown. Do not combine this integration with the
     legacy AW Query factory on the same Query.

   Note: `Ready` records route-installation acknowledgement; native acceptance
   remains responsible for proving each future Query installs Hooks and adopts
   returned effects.

| Method | Effect |
| --- | --- |
| `await instance.connect()` | Runs one bounded connection attempt. Returns `false` only for `native_fallback` transport absence or unfinished registration. |
| `instance.start()` | Starts one background reconnect loop. A background connection attempt lets Node.js exit when the application has no more work. Use `await instance.connect()` to wait for the result. Inspect `state` and `lastError` for status. |
| `await instance.stop()` | Stops reconnection, pauses background retries and waits for the current release. Pending releases stay queued. Call `instance.start()` or `instance.listen()` to resume retries. |
| `await instance.retryRelease()` | Retries up to four queued releases. The batch stops at the first failure. You can call this method while background retries are paused. |
| `await instance.close()` | Stops background work and attempts to release all remaining Scopes and the registration. The native daemon and shared Service keep running. |

The Node.js SDK writes diagnostics to standard error on a best-effort basis.
It can drop a message if a pipe is full or closed, a socket is blocking, or
a Worker owns the stream. Check the SDK state and the result of explicit
close to confirm cleanup.

## Availability and task ownership

| Mode | Service absent or connection lost | Explicit error or denial |
| --- | --- | --- |
| `required` | Reject the operation | Preserve the failure or denial |
| `native_fallback` | Return neutral AW callbacks after bounded detection | Preserve the failure or denial |

- **Timeouts**. Lifecycle RPCs default to 1000 ms. `LanguageSource.create()`
  allows 5000 ms each for registration (`register_sdk`) and opening a task
  Scope (`open_scope`). The Service discovers Providers during both operations.
  An explicit `timeoutMs` applies to all lifecycle RPCs.
  Callback RPCs allow at least the admitted event budget plus 1000 ms for
  transport. The Service shares the event deadline across ordered steps.
- **Connection loss and recovery**: The first transport failure retires the
  connection. In `native_fallback`, active tasks stay in fallback and later
  callbacks return immediately. In `required`, active tasks stay failed and new
  protected tasks fail until recovery. Background reconnection retries transport
  unavailability in both modes, but stops on explicit protocol or configuration
  errors. Recovery registers and confirms Ready for new tasks only. AW never
  replays callbacks, tools, or uncertain Provider invocations; already-adopted
  input or result changes remain in the native task.
- **Cancellation and error propagation**: Pass `AbortSignal` to
  `instance.task({ signal })` or `task.invoke`; user cancellation remains
  cancellation. Protocol mismatch, malformed input, configuration rejection, and
  remote deadline errors remain errors. Qoder before-hook failures deny the
  tool; the [public Qoder bridge](#configuration-driven-qoder-integration) handles
  post-hook failures per call without interrupting the Query (low-level
  `integration.failure` exposes the fixed diagnostic).
- **Event cleanup**: While the Service is reachable, failed or cancelled
  callback RPCs drain their event before propagating the error. If native code
  stops between ordered steps, call `await task.closeEvent(hook, originalPayload)`
  (it uses an independent bounded request even when the caller signal is
  aborted). Closing an interrupted event keeps the Task usable and prevents late
  steps from reopening that event.

## Mark a tool thread with the dispatch identity

Use `SessionCarrier` when your runtime supplies a synchronous thread writer and
manages policy readiness. Use one carrier per writer. Before the first private
access, confirm that the policy is active and the SDK Task is acknowledged.
Pass the session ID and epoch from the trusted dispatch. Keep the original
epoch when work resumes. The writer must check the SDK instance and reject
stale generations.

The examples use application functions that read a file on the calling thread.
`publish` receives an immutable identity with `instance_id`, `session_id` and
`session_epoch` in Python or `instanceId`, `sessionId` and `sessionEpoch` in Node.js.
Write the identity on the current thread. Clear it on `None` or `null`. Return
`true` (Python `True`) only after the write succeeds. A rejected write must leave
the previous state intact.

```python
from aw_sdk.session_carrier import SessionCarrier

carrier = SessionCarrier(publish)
result = carrier.run_tool_sync(task, session_id, epoch, read_file)
```

```js
import { SessionCarrier } from "@anolisa/aw-sdk/tid-carrier";

const carrier = new SessionCarrier(publish);
const result = carrier.runToolSync(task, sessionId, epoch, readFileSync);
```

Call the carrier inside the synchronous operation on a runtime-owned thread.
For work on another thread, call the carrier in that worker. The SDK restores
the previous marker on return or error. If restoration fails, retire the worker
before any other job can use the thread. Keep async scheduling, generators and
Node.js `fs.promises` outside this boundary. If the tool returns an async
iterable, the SDK raises `tid_carrier_unsupported_tool` without reading it.

This path requires no slot registry or policy RPC. The application supplies the
writer and verifies enforcement separately. For the existing Linux array ABI,
use [TidCarrier](../providers/sec-core.md#attribute-custom-sdk-tools).

### Publish a Node.js identity across asynchronous callbacks

Use one `AsyncSessionCarrier` per event loop with a synchronous, non-reentrant
writer. Keep the acknowledged SDK Task open until the returned Promise settles.
Use the original `sessionKey` from the trusted dispatch. Allocate a unique key
for each session lifetime. Give a recreated session a new key. Queued work
keeps its original key. Supply a nonblank string of at most 256 UTF-8 bytes
without control characters. The carrier preserves the exact key.

The writer receives a frozen `{ instanceId, sessionKey }` or `null` to clear
the marker. Return `true` after each successful write. The tool must return a
native Promise that covers all asynchronous work owned by the call.

```js
import { AsyncSessionCarrier } from "@anolisa/aw-sdk/tid-carrier";
import { readFile } from "node:fs/promises";

const carrier = new AsyncSessionCarrier(publish);
const data = await carrier.runTool(task, sessionKey, () => readFile(path));
```

For repeated or concurrent calls, bind the trusted key once. Each
`binding.run` uses the original Task and connection. If either changes,
create a new binding after admission. This example reads the files in
`paths` with the same `signal` that you passed to `instance.task({ signal })`.

```js
const binding = carrier.bindSession(task, sessionKey);
try {
  for (const path of paths) {
    await binding.run(() => readFile(path, { signal }));
  }
} finally {
  binding.close();
}
```

By default, `AsyncSessionCarrier` lets accepted calls finish after
`binding.close()`. New calls fail with `tid_carrier_closed`. Keep the Task
open until all accepted calls finish.

The optional Sight writer uses `revokeOnClose: true`. You can also pass
this option to `new AsyncSessionCarrier(publish, { revokeOnClose: true })`.
Closing a binding immediately rejects new calls and bound callback entry
with `tid_carrier_session_unacknowledged`. The carrier stops publishing
the key on resumption. A pending call that would succeed rejects with the
same error when it settles. Ordinary Promise continuations can still run
without the marker. Use `bindCallback` for each protected entry and pass
the Task signal to each tool for cancellation. Use `AbortSignal.any` to
include a tool's own signal. Enforce access independently at the point of use.

The carrier records the active dispatch when Node creates an asynchronous
resource. It publishes that identity on callback entry and restores the
previous marker at each return, including nested calls on the same resource.
A resource created outside a dispatch runs without a marker. Work detached
after settlement loses that identity. Give background operations their own
admitted lifetime. Create a separate carrier in each Worker. Do not mix
writers on the same thread.

A shared EventEmitter calls listeners in the sender's context. For a listener
owned by the registering dispatch, call `carrier.bindCallback(onMessage)`
inside `runTool` or `binding.run`. Use the returned function for registration
and removal.
In this example, `emitter` is shared, `onMessage` handles the event, and
`drain()` waits for all work that belongs to this dispatch.

```js
await carrier.runTool(task, sessionKey, async () => {
  const listener = carrier.bindCallback(onMessage);
  emitter.on("message", listener);
  try {
    await drain();
  } finally {
    emitter.off("message", listener);
  }
});
```

The bound function checks the original Task and publishes the captured key
before entry. It restores the sender's marker on return or throw. An expired
binding or a failed publication causes a synchronous exception before the
listener runs. Handle this at the call site. A bound listener cannot extend
the dispatch lifetime. After an `await`, call a bound function at each
sensitive operation that needs this entry check.

A failed entry prevents the operation. A later write failure retires the carrier
and prevents successful completion. If the tool and marker restoration both
fail, `runTool` reports `tid_carrier_publication_failed` and preserves the
tool error in `cause`. A callback can still execute after a hook failure.
Stop new dispatches and retire the affected worker. Never retry an
operation whose effects are unknown. Require independent enforcement for
mandatory isolation.

#### Optional libuv file pool experiment

The SDK package includes `examples/libuv`. JavaScript publication alone covers
the calling thread. The optional launcher example transfers a v3 digest to the
file worker on an unmodified Linux x86-64 Node 24.14.0 build with libuv 1.51.0.
The smoke test passed on a 5.10.134 kernel with BPF atomic support and on
a 6.6 kernel with libbpf 1.2.2. Check each target kernel and Node build.

Use a trusted launcher in the initial PID namespace and libbpf 1.2 or later.
The kernel must support PID namespace helpers and 64-bit BPF atomic
compare-and-exchange. Supply a private, writable, mmapable BPF array of
1024 rows of 64 bytes. Verify the AgentSight v3 handoff and use a
matching writer with the same table. A layout check alone cannot verify the
digest format. Confirm policy readiness for the dispatched key before the
first protected operation. The default `createSessionWriter` uses a different
layout.

1. Verify the exact Node build and its private `uv__work_submit`,
   `uv__fs_work` and `uv__fs_done` symbols. Check the argument layout and
   file scheduling path on that build. Verify the program object and table owner.
2. Hold the newly created child before exec. Zero-initialize an
   `aw_uv_attachment` and call `aw_uv_attach` from `attach.h` with its host PID,
   the verified Node FD, table FD and object path. On a load or attach error,
   keep the barrier closed and stop the child. On success, execute that binary.
   Keep the links until the child exits. Keep BPF privileges in the launcher.
3. Read `aw_uv_read` after a controlled file operation. Require zero errors and
   positive, matching enter and clear counts. At drain, submissions must equal
   entries plus cancellations. Call `aw_uv_detach` after exit. Reject unsupported
   builds, collisions or unverified coverage before admitting protected work.

The probe follows file pool submissions and releases cancelled requests. It
cannot block a syscall. It does not cover other pools, io_uring or subprocesses.
For a privileged smoke test on an isolated host, review the source and run the
following commands from a private copy of `examples/libuv`. Set `NODE_BIN` to
the verified absolute Node path. Run `--check` on each target kernel.
It loads the actual profile and reports
`libuv session profile loaded without attaching probes`. This checks the
kernel and launcher permissions. Use the subsequent Node test to verify
attachment and file pool execution. Expect `libuv session smoke passed`.

If the verifier reports `BPF_STX uses reserved fields` for `enter_file`,
check whether the kernel supports `BPF_CMPXCHG`. The release number alone
cannot confirm a backport. Keep this path disabled if the check fails.
The SDK writer and the probe must claim rows atomically.

```sh
clang -g -O2 -target bpf -mcpu=v3 -D__TARGET_ARCH_x86 -c session.bpf.c -o session.bpf.o
cc -Wall -Werror -O2 smoke.c -lbpf -o smoke
timeout 15s sudo ./smoke --check
timeout 15s sudo ./smoke "$NODE_BIN"
```

## Cooperative attach and detach

An application can publish its installed SDK listener with `instance.listen()`
even before AW starts. Choose either `start()` or `listen()` as the background
owner; await `stop()` before switching. Pass `instance.listen({ automatic: true })`
to enable automatic registration together with CLI control. Direct `connect()`
remains available before starting the listener.

1. Under the same Linux user, list discovered SDK instances and note the exact
   `application_id`:

```bash
AW_MANAGEMENT_SOCKET=/absolute/private/aw.sock
aw instance list --socket "$AW_MANAGEMENT_SOCKET"
```

2. Attach or detach the selected instance:

```bash
AW_SDK_INSTANCE=application_id_from_list
aw connect --socket "$AW_MANAGEMENT_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
aw disconnect --socket "$AW_MANAGEMENT_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
```

3. Verify that each command prints `completed` (meaning the application
   confirmed Ready or released its idle registration).

### Cooperative control rules and troubleshooting

| Condition | Behavior / Action |
| --- | --- |
| Active tasks exist during `disconnect` | Returns `sdk_control_busy`. Let tasks finish, then retry `aw disconnect`. |
| CLI times out (`--timeout-ms`, default 5000, range 100–30000) or is interrupted | Confirmation state is unknown. Run `aw instance list` (or `aw service status`) before issuing another command; expired requests cannot be activated by a late Ready. |
| The Service confirms that the current registration ended | An enabled SDK listener registers again and confirms Ready for new tasks. Existing tasks keep their failure or fallback state. |
| Service restarts | Discovery IDs change. Run `aw instance list` again before selecting an instance. |
| Two SDK instances share one PID | Each instance has a distinct `application_id`; use `--sdk-instance` instead of `--sdk-pid`. |
| Instance was explicitly detached | Stays detached across Service recovery until another `aw connect`. Native application and Service keep running. |
| Security boundary | Only processes running an active SDK listener can attach. The private socket accepts only the Service user, verifies PID and start time, and never changes availability mode or installs Hooks remotely. |

Call `await instance.stop()` to withdraw discovery and stop polling; call
`await instance.close()` to also release owned tasks and registration.

## Verified coverage

- **Qoder public Hooks**: The integration uses `UserPromptSubmit`, `PreToolUse`,
  `PostToolUse`, and `PostToolUseFailure`, preserving existing Hook groups and
  appending AW callbacks. Because the Worker can run Hook groups concurrently,
  native observers can still see the original result; verify combined behavior if
  another Hook also replaces output. On tools matched by a Before policy, the
  bridge rejects an application `PreToolUse` Hook's `updatedInput`; native
  permission handling can still alter arguments after the Hook boundary.
- **Pinned acceptance**: SDK 1.0.56 / Worker 1.1.78 acceptance verifies real
  Bash execution, native Hook coexistence, AW loss and new-task recovery,
  exactly-once side effects, AW and native denials with zero tool side effects,
  and replaced Bash results delivered to WarmQuery and the next model turn while
  native Post Hooks see original output. The package never imports Qoder at root
  or reads private binding files. Other versions negotiate declared capabilities
  and require version-specific acceptance.
- **Scope boundary**: The resident `aw run` path keeps managed MCP, private
  credentials, and pinned Worker integration. The public-Hook SDK does not
  provide those managed seams yet; keep native MCP options in the application.
  Skill checks require the canonical Adapter resolver and native query
  interfaces. Validate input rewriting and Skill/MCP combinations before
  production rollout.

See the
[SDK protocol](../../../../../src/aw/docs/design/en/runtime/native-sdk.md) for
wire contracts and the [Qoder guide](../agents/qoder-sdk.md) for the managed
entrypoint.
