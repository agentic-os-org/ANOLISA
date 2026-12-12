# Application-owned Runtime SDK

[中文版](../../../zh/aw/deployment/native-sdk.md)

Use `@anolisa/aw-sdk` or the asynchronous `anolisa-aw-sdk` Python package when
an application owns startup and needs shared AW policy and lifecycle management.
Both core packages provide connection transport, `Instance`, `Task`, `Admission`,
`TaskScope`, Deployment Descriptor loading, cooperative control, and the
framework-free language-level Source Runtime (`@anolisa/aw-sdk/sources` and
`aw_sdk.sources`). Framework-specific integrations ship as separate optional
adapter packages (`@anolisa/aw-sdk-qoder`, `@anolisa/aw-sdk-pi`, `@anolisa/aw-sdk-deepseek-harness`, `@anolisa/aw-sdk-openclaw`,
`anolisa-aw-sdk-qwenpaw`, and `anolisa-aw-sdk-claude`) rather than being bundled
into the core packages. Linux is required; the Node packages need Node.js 22+.
Install AW and Providers separately. These source-built candidate packages await
publication through the AW release process.

Build AW from the same candidate revision as the language package. Existing
releases without `aw-sdk/v1` reject connection; cooperative control additionally
requires `aw-sdk-control/v1`. These source-built packages do not upgrade AW.

The core npm package also ships two explicit CLI-gateway subpaths,
`./codex-gateway` and `./codex-worker`. They use the Node standard library and
a Python standard-library lifecycle shim to communicate with the installed
Codex CLI. Importing the SDK root loads neither subpath. Both fit in the
eight-package distribution.

## Package layout (7 candidate packages)

The candidate build produces 2 framework-free core packages and 5 optional framework adapter packages
(3 Python wheels and 4 npm tarballs). Obtain the core and dual-language SDK
packages from your applicable distribution channel (such as OS packages when
available, published release/CI archives, or a
[source build](../../../../../contribute/en/aw/building.md)), and verify artifact
integrity following the [installation guide](../../../../user-guide/en/aw/installation.md#get-a-package).
Each adapter package pins the matching core package version and is installed
only when your application uses that framework:

| Language | Package | Role | Primary import | Descriptor profile |
| --- | --- | --- | --- | --- |
| Python (`>=3.11`) | `anolisa-aw-sdk` (core) | Transport, `Instance`/`Task`/`Admission`/`TaskScope`, Descriptor loader, cooperative control, `LanguageSource` | `aw_sdk`, `aw_sdk.sources` | — (`adapter: sdk`) |
| Python (`>=3.11`) | `anolisa-aw-sdk-claude` (optional) | Resident Claude Agent SDK worker | `aw_sdk_claude` (`ResidentClaude`) | `claude-resident-hooks` |
| Python (`>=3.11`) | `anolisa-aw-sdk-qwenpaw` (optional) | QwenPaw native plugin & deferred after-only plugin | `aw_sdk_qwenpaw` (`QwenPawPlugin`, `AfterOnlyPlugin`) | `qwenpaw-installed-native-hooks` |
| TypeScript / Node (`>=22.19`) | `@anolisa/aw-sdk-deepseek-harness` | [Cordis Bridge](../agents/deepseek-harness.md) | `createDeepSeekBridge` | `deepseek-cordis-hooks` |
| TypeScript / Node (`>=22`) | `@anolisa/aw-sdk` (core) | Transport, `Instance`/`Task`/`Admission`/`TaskScope`, Descriptor loader, cooperative control, `LanguageSource` | `@anolisa/aw-sdk`, `@anolisa/aw-sdk/sources` | — (`adapter: sdk`) |
| TypeScript / Node (`>=22`) | `@anolisa/aw-sdk-qoder` (optional) | Public-Hook Qoder Agent SDK bridge | `@anolisa/aw-sdk-qoder` (`createQoderBridge`) | `qoder-public-hooks` |
| TypeScript / Node (`>=22.19`) | `@anolisa/aw-sdk-pi` (optional) | Resident Pi coding agent worker | `@anolisa/aw-sdk-pi` (`runPiWorker`) | `pi-worker-hooks` |

Choose your integration path:

- **Custom Python or Node.js Agent (zero Rust Adapter)**: Install only the core
  package and instrument input/tool methods with `LanguageSource`
  ([Framework-free integration](#framework-free-integration)).
- **Resident framework application**: Install core + the matching optional
  adapter package, compile startup hints with `aw config descriptor`, start the
  application natively, and attach with `aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID`
  ([Deployment Descriptor](#deployment-descriptor)).

For an `aw/v1alpha2` policy, add `--write-config /absolute/aw-effective.json` to
`aw config descriptor`. After admission succeeds, AW writes the exact expanded
JSON as a new private file. Pass that file as the SDK's `configFile` /
`config_file`; its bytes match `configuration_sha256`, including Provider private
configuration required by registration. Keep it private and regenerate it with
the descriptor. The Descriptor itself still omits Provider parameters.

```bash
aw config descriptor --config /absolute/aw.yaml --agent pi \
  --profile pi-worker-hooks --write-config /absolute/aw-effective.json \
  > /absolute/aw-pi.descriptor.json
```

## Configuration-driven Qoder integration

Install `@anolisa/aw-sdk` together with the optional `@anolisa/aw-sdk-qoder`
adapter package. Use `createQoderBridge` (imported from `@anolisa/aw-sdk-qoder`
or forwarded through `@anolisa/aw-sdk/qoder`) to retain the native Node entrypoint, daemon, authentication,
model settings, permissions and Hook groups. The bridge reads the same owned
`aw.yaml` used by deployment, installs public Qoder Hooks and publishes cooperative
attachment support. A deployment-generated Descriptor lets initialization read
validated wiring without starting a configuration-parser subprocess. Without
`descriptorFile`, AW's offline `config show` parser reads YAML or JSON once through
a bounded CLI invocation. Neither path starts AW or sec-core.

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

Set `spec.daemon.endpoint` or `spec.daemon.state_dir` to an explicit private
absolute path; this bridge rejects configurations with both paths set to `auto`.
A single `qoder-sdk` target is selected automatically; pass `target` when the
configuration contains several. The bridge defaults to `availability: "native_fallback"`.
This requires `required: false` on every applicable enabled event. Otherwise
choose `availability: "required"` explicitly. Invalid configuration and conflicting
availability settings fail installation.

If the first callback cannot obtain a policy snapshot, AW denies that tool or
configured input locally. Text without an input check can proceed. After admission,
a disconnected Query keeps its own selectors. AW denies tools that need a blocking
check or a result replacement and leaves unrelated calls alone. New Queries can
acquire fresh routes after reconnection. With an explicit tool policy, a new
route must fit the bridge's installed event, assurance and tool selectors.
For example, adding post-tool compression to a before-only deployment requires
closing the bridge and recreating it with the updated configuration and descriptor.
Registration or Task admission reports `qoder_bridge_reinstall_required` when
the new route exceeds those subscriptions. AW never replays the tool.

The `qoder-public-hooks` profile supports configured input and tool-before
observation and blocking, plus tool-after observation and `replace_result`.
A replacement step uses `on_error: report` and runs last after the observation
steps. All steps receive the original tool result. The adapter returns
`hookSpecificOutput.updatedToolOutput` on `PostToolUse` for a supported text
slot and preserves the rest of the tool result. If the Service confirms and
audits a recoverable failure of the selected replacement Provider, AW returns
a fixed error message in place of the entire result, including metadata. The
tool has already run. The Query can use another tool without replaying it.
A failed report-only observer leaves subsequent checks in place.
If attachment fails after execution, the bridge also replaces an unchecked
protected success result in full. AW cleanup errors leave native completion,
cancellation and iterator errors intact.

**Failure output limitation.** On `PostToolUseFailure`, an unavailable check
returns `decision: "block"`. Worker 1.1.78 replaces a returned error result,
but rethrows exceptions raised directly by the tool even after this callback.
Sanitize exceptions in the tool itself. Avoid this public integration for tools
that can throw sensitive text unless another verified boundary protects it.

When no checks are configured for a tool phase, auxiliary observation can
reach its size or callback count limit. AW records an audit gap and lets the
tool continue after verifying its identity. An oversized callback outside
all configured selectors can also continue when the Service verifies the
correlation, checks any managed invocation and finds no existing event. Matching
checks and transport frame limits still apply.

After native application readiness, deployment prepares sec-core in the background
and runs under the application user:

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

With `daemon.startup: on_demand`, this command starts or reuses AW. The PID must
belong to the Node application running the installed bridge. The bridge installs
`SessionStart` and `UserPromptSubmit` only for their respective enabled events.
With both events disabled, model inference can overlap attachment and the first
`PreToolUse` fixes the Task policy. Required admission waits up to
`attachTimeoutMs` (5000 ms by default). Optional admission can deny the tool immediately when its routes are unknown. An internal tool-before observation still correlates an
after-only policy. Once admitted, each Query uses one Scope.

Current `qoder-public-hooks` deployment descriptors include the optional
`observe_session_start` hint when `session.start` is enabled for the target.
The bridge reads older descriptors with the hint absent as disabled. Regenerate the descriptor when enabling
`session.start`, and restart the bridge when changing either startup event.

`aw.query` accepts the original Query input and returns a proxy preserving native
methods. Consumption completion, early iterator return and explicit `close()`
close the native Query and its Scope. Application shutdown closes remaining
Queries. Each Query's `cwd` and copied environment define its task context;
`QODER_PERSONAL_ACCESS_TOKEN` stays with native authentication and is excluded from
AW Hook environments. Other sensitive variables should be excluded through the
bridge's `environment` option. Keep one AW integration per Query. This path uses
public Hooks and adds no module patch or preload to the native SDK.

## Pi worker integration

Install `@anolisa/aw-sdk` together with the optional `@anolisa/aw-sdk-pi`
adapter package on Node.js 22.19 or later (legacy `@anolisa/aw-sdk/pi` forwards
to `@anolisa/aw-sdk-pi` when installed).
Existing application modules export `createSession({ sdk, cwd, args, ...options })`
and `runWorker({ args, createSession, closeSession, withSession })`. Keep native
model setup, settings, tools and callbacks in the application factory. Use the
supplied `createSession` and `session.prompt()` for protected work.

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

Compile the descriptor with the `pi-worker-hooks` profile at deployment so the
worker starts without `aw config show`; omit `descriptorFile` to use the offline
parser. Configure a Pi target with an explicit daemon endpoint or state
directory. The process publishes the SDK listener before entering the worker.
Pass `automatic: true` when a restarted resident worker should automatically
register and reconnect to the configured Service without external PID tracking
(`automatic` defaults to `false`).
Deployment attaches under the application's Linux user. AW is always required.

```bash
aw config descriptor --config /absolute/aw.yaml --agent pi \
  --profile pi-worker-hooks > /absolute/aw-pi.descriptor.json
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

Release support comes from the same Pi Adapter capability declaration that
`aw run` uses; the SDK entry adds no version check of its own. Any installed
Coding Agent and Agent Core release is accepted. The worker declares
`withhold_result` only for an identical stable pair inside the verified
0.84.2–1.5.2 range that also exposes the native event dispatch seam. Other
releases keep the tool Hooks, and a configuration that needs strict result
protection is rejected at registration rather than silently degraded. The SDK
input and strict-output suites run on the pinned 0.84.2, 1.3.0 and 1.5.2 releases.
For the result shapes that support partial PII masking, see the [Pi tool output guide](../agents/pi.md).

AW is required for session creation. `attachTimeoutMs` bounds the wait for Ready
and defaults to 5000 ms. Each session uses one acknowledged Scope. The worker
validates and installs the native hooks before acknowledging the Scope. Close
the session to drain work and release its policy snapshot. Session Scopes reuse
the managed resident Scope protocol, carried by an SDK Task that owns
registration, acknowledgement, renewal and release. The existing
`run(session, { args, createSession, closeSession })` factory is also supported
with tool policies. Input submission requires `runWorker`; enabling it for a
worker that started with tool-only configuration requires a restart.

## Shared admission boundary

TypeScript and Python export `Admission` alongside `Instance` and `Task`.
A Source installs its native callbacks first, then creates one Admission for each
native request with the installed event set and copied workspace/environment.
Call `prepare()` before the earliest protected input or first tool. The common
SDK owns bounded Ready waiting, one Task, cancellation and close; the Source owns
native capture, field mapping and adoption. Service, Host and executor retain
policy admission and Provider execution.

An installed `input.submit` route waits for preparation even with optional
availability. Optional input may fall back only after its attachment deadline;
explicit errors and cancellation still propagate. Required tool admission waits;
optional tool-only admission fixes native fallback immediately when detached.
Calling `close()` cancels pending admission, so stop/drain native work before
releasing its Task. Sources must call `prepare()` at the appropriate boundary;
the SDK does not infer model dispatch or tool execution from a PID.

The Qoder bridge and configured [QwenPaw plugin](python-sdk.md#install-and-integrate)
reuse this common lifecycle. Deployment Descriptors use the existing installed
capability profiles. Automatic Source discovery and resolution remain planned.

For a generic `adapter: sdk` target without builtins, pass
`--profile application-hooks` to `aw config descriptor`. This selects the
public `aw-hook-source/v1` application capability ceiling.

## Builtin instrumentation profiles

Use a builtin profile to apply tool policy to an existing MCP client without editing
its call sites. Install the AW core SDK in the application's environment and use the
interpreter's normal startup path. Select the target matching your application in
the `spec.agents` section of your AW configuration.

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

| Profile | Verified client | Protected method |
| --- | --- | --- |
| `mcp.client.python` | `mcp` 1.26.0, 1.29.1, 1.30.0, and 2.3.0 on CPython 3.11 | `mcp.client.session.ClientSession.call_tool` |
| `mcp.client.ts` | `@modelcontextprotocol/sdk` 1.32.2, Node.js ESM | `Client.prototype.callTool` from `@modelcontextprotocol/sdk/client/index.js` |

AW checks the package version and the client method fingerprint before admitting
the call. The Python fingerprint depends on the interpreter bytecode. The Node.js
profile pins the ESM export. CommonJS loads a different implementation and fails
fingerprint verification.

Both SDKs accept calls that omit `arguments`. AW checks an omitted argument
object as `{}` and leaves it omitted unless `tool.before` supplies a replacement.
Python accepts positional and keyword arguments. The policy can also block the
call before it reaches the server.

Use `tool.after` with a result filter to replace the first content item's `text`
in the returned MCP result. Additional items, structured content and metadata are
outside the filter's scope. Choose `on_error: withhold_result` to withhold delivery
when the filter fails after execution, including when the text is missing. With
`on_error: report`, observation and replacement steps receive a `tool.after`
event for the missing text, and the caller receives the original result. When
tools share a Scope, these actions follow the event and step selectors that
match each call. With an older service that omits selectors,
the SDK applies the strictest result requirement in that Scope. The MCP transport
keeps stdout for protocol traffic. See [tool policy configuration](../../../../user-guide/en/aw/configuration.md).

Set `config` to the absolute configuration path and `target` to the SDK target.
Run `aw run --config "$config" --agent "$target"` to launch the configured
application with required AW protection. AW owns the preload files and the
application process group. It removes the files when the group exits. If the
process exits without confirming SDK drain, `aw run` reports
`source_cleanup_unconfirmed` and returns a failure. Python uses an SDK loop
in a daemon thread and a process Scope for calls outside an explicit
`async with preloaded_profile_source.request()` context. A forked Python worker that calls an
inherited profile raises `source_inherited_across_fork`. Run profiled calls in
the process that started the SDK.

For an application that owns startup, set `directory` to an absolute private
startup directory and run:

```bash
aw instance setup --config "$config" --agent "$target" --directory "$directory"
```

Apply the returned `environment` entries to the application's startup
environment. Python's shim chains the existing `sitecustomize`. Node.js
retains the application's existing `NODE_OPTIONS`. The preload consumes its
bootstrap environment before starting application work. Run
`aw connect --config "$config" --sdk-pid APPLICATION_PID` to attach the live
application and `aw disconnect --config "$config" --sdk-instance APPLICATION_ID`
to release an idle connection. The attach result supplies `application_id`.
Each new cooperative call or explicit request admits a Scope through the
current connection. Required calls wait for a verified attachment within the
SDK deadline.

To compile the same descriptor for inspection, run
`aw config descriptor --config "$config" --agent "$target"` and install its
output with mode `0400` if passing it to the SDK. Re-run setup into a fresh
private directory after changing the configuration or the bundled profile
version. Once the application has exited, remove the files listed by setup.

## Custom function fingerprints

Start with the [profile schema](../../../../../src/aw/crates/aw-contracts/schemas/instrumentation-profile-v1alpha1.schema.json).
The [Python MCP profile](../../../../../src/aw/crates/aw-contracts/src/instrumentation/builtin/mcp.client.python.json)
shows how `tool.before` and `tool.after` map arguments and results.
Choose an application-specific ID and set `module`, `qualname`, `call` and
`fields` to match the installed application function.

Compute the function pin in the deployed package and interpreter environment.
Replace the sample module and function below with the application entrypoint.
Use the Python or Node command for each declared target, write its output to
`code_sha256`, then hash the finished profile file for `sdk.profile_files`.

```sh
python -c 'from app.tools import run; from aw_sdk.profile_source import function_code_sha256; print(function_code_sha256(run))'
node --input-type=module -e 'import {run} from "app-tools"; import {functionCodeSha256} from "@anolisa/aw-sdk/profile-source"; console.log(functionCodeSha256(run))'
sha256sum /opt/app/profiles/tools.json
```

Python hashes AW's versioned encoding of the unwrapped code object. Use the
same Python version and optimization flags as the application. Node hashes
the UTF-8 result of `Function.prototype.toString` after trimming the ends and
normalizing CRLF to LF. Use the same package export as the application.

Set the profile's `origin` to `custom` and declare a compatible `package.versions`
range. Use the same managed launch or cooperative setup commands above. The
CLI reads each pinned file once per compilation and uses the same bytes for
the descriptor digest and SDK startup payload. Each new Service admission
checks the files again, including cooperative reattachment.

Both SDKs follow the same order. `probe()` checks declarations and already
loaded targets. `install()` installs import hooks. `verify()` runs custom
module initializers and checks fingerprints and wrappers. Builtin targets
can still load on demand. `activate()` rechecks installed bindings before
registration. When using the SDK directly, pass trusted profiles to
`probe()` because custom code runs during `verify()`.
For a Python script, preload temporarily includes the script directory so
sibling modules resolve during verification. Python safe-path mode still
excludes that implicit directory.

Node verifies the import entry when available. A separate require build is
checked when loaded and must match the same pin. A cyclic import can save a
function reference, but must defer calls until the wrapper is ready. With the
public SDK, pass the original file bytes to `probe()` and supply
`descriptorFile` and `configFile` to `activate()` for custom registration.

A mismatch during verification stops startup. When deploying a new function,
update both pins, regenerate setup files, and restart the application.

If a deployment descriptor binds any custom profile in `required` mode,
defer wrapped calls until activation completes. Earlier calls, including
those from module initializers, fail immediately with `source_unavailable`.
Code that bypasses wrappers can still produce side effects during import.
Direct SDK probes and `native_fallback` retain their existing startup behavior.

Each registration must match the Service's full profile digest set for a custom
deployment. Unrelated policy edits can keep the same binding. On
`source_profile_binding_mismatch`, regenerate setup files and restart the app.
Upgrade the Service and SDK together before deploying custom profiles.

Both SDKs recheck wrappers when attaching. Keep nested ESM export owners stable
while attached. Replacing an object such as `tools` can expose an unwrapped
`tools.run` until restart, even when the function fingerprint stays the same.

For a complete Node example, copy [custom-profile.mjs](../../../../../src/aw/sdk/typescript/examples/custom-profile.mjs)
into the application directory with the AW SDK installed. It assumes
`app-tools@1.0.0` exports a synchronous `run(input)` with JSON input.
Adjust the package, version and argument mapping to match your application.
Run `node custom-profile.mjs && sha256sum tools.json` in a directory without
an existing `tools.json`. Put its absolute path and digest in
[`sdk.profile_files`](../../../../user-guide/en/aw/configuration.md#pin-application-tool-functions).

Node checks the wrapper on each declared export before registration. ESM
imports that resolve to that export within the same package also use the
wrapper. For `require()`, the SDK matches the resolved file against both
the import and require entrypoints. If the SDK cannot guard the raw export,
the load fails. Use ESM `import` for that target.
An import-only CommonJS export without a verified wrapper fails
startup. Install before loading callers. Local calls inside the defining
module and previously saved function references can bypass the export.
Test a denied call through the application and confirm that the tool has
no side effects. Check initialization order if modules import each other.

## Deployment Descriptor

For resident framework applications, the cooperative attachment workflow has
three steps:

1. **Compile a config-bound Descriptor at deployment** (skips runtime YAML
   parsing and `aw` subprocess startup):

```bash
umask 077
aw config descriptor --config /absolute/aw.yaml --agent sdk \
  --profile qoder-public-hooks > /absolute/aw-sdk.json
```

2. **Start the application natively** with both absolute paths (`configFile` and
   `descriptorFile`) so it installs native Hooks and publishes its SDK listener:

```javascript
const aw = await createQoderBridge({
  configFile: "/absolute/aw.yaml",
  descriptorFile: "/absolute/aw-sdk.json",
  query,
});
```

3. **Attach cooperatively by PID** under the same Linux user once the
   application and any external Provider backends are ready:

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID --timeout-ms 10000
```

With `daemon.startup: on_demand`, `aw connect --sdk-pid` starts or reuses AW,
waits for the process to publish its SDK listener and confirms Ready without
launching the Agent or injecting into arbitrary PIDs.

Generate the Descriptor using the same AW build and exact configuration file
that the application and Service will use. Check the command's exit status
before publishing the output; generate into a staging location and install the
JSON together with `aw.yaml` before starting the application.
If a `claude-resident-hooks` Descriptor contains a nonempty
`allow_plaintext_http_hosts` list, install the Descriptor with all write bits
cleared (for example, mode `0400`).

| Target framework | `--profile` | SDK entrypoint |
| --- | --- | --- |
| Qoder SDK | `qoder-public-hooks` | `createQoderBridge(..., descriptorFile)` (`@anolisa/aw-sdk-qoder`) |
| Codex 0.166.0 gateway | `codex-gateway-hooks` | [Cooperative worker](../agents/codex.md#attach-after-app-server-initialization) (`@anolisa/aw-sdk/codex-worker`) |
| DeepSeek Harness | `deepseek-cordis-hooks` | `createDeepSeekBridge({ configFile, descriptorFile })` |
| Pi SDK | `pi-worker-hooks` | `runPiWorker({ ..., descriptorFile })` (`@anolisa/aw-sdk-pi`) |
| QwenPaw | `qwenpaw-installed-native-hooks` | `QwenPawPlugin.from_config(..., descriptor_file=...)` (`anolisa-aw-sdk-qwenpaw`) |
| Claude SDK | `claude-resident-hooks` | `ResidentClaude.from_config(..., descriptor_file=...)` (`anolisa-aw-sdk-claude`) |

A profile version names the Hook contract and does not track the native package version.
Compilation applies the existing capability admission rules and records the
target, profile, explicit socket, input boundary and availability. It starts no
Service, Provider or native application. The QwenPaw profile requires service
availability; Qoder records whether applicable events require protection. In both
loading paths, Qoder retains the caller's availability choice and defaults to
`native_fallback`. Pass `availability: "required"` explicitly when the descriptor
requires it; a conflicting choice fails before installing the listener.

SDK loading validates the schema version, exact profile and optional explicit
target, then hashes the raw configuration bytes. Each input must be an application-user-owned regular
file of at most 4 MiB, with one hard link, no special mode bits and no group/world
write permission. Use an absolute path without symlinks or `..`; the immediate
parent must also be application-user-owned and not group/world writable. A missing, malformed, mismatched or stale Descriptor fails
initialization; an explicit Descriptor never falls back to `config show` or
native execution. Even a whitespace-only configuration edit requires regeneration.
The loading path invokes no AW executable and parses no YAML.

The Descriptor compiler and both SDK readers support ext2/3/4, XFS, Btrfs, tmpfs and OverlayFS,
checking both the open file and its pinned parent. Other filesystems are rejected;
select the existing CLI-loading API explicitly when deploying there. Node accepts
read-only POSIX ACL entries when their effective write mask passes the mode check.
Python and the CLI additionally reject extended file ACLs and native ACLs on the
parent. Deploy plain files without extended ACLs for the same behavior in both
languages.

The Descriptor and configuration, including their parent directories, must be
controlled by the trusted deployment owner. The digest detects a mismatched
configuration; it does not authenticate the publisher or prevent a writer from
changing wiring hints. Service still owns policy admission and execution.
Drain the application, deploy a matching pair and restart when wiring changes.
To return to offline CLI loading, omit `descriptorFile` / `descriptor_file` and
restart with the corresponding AW executable available.

## Framework-free integration

For Linux file tools and child creation, see [custom SDK tool attribution](../providers/sec-core.md#attribute-custom-sdk-tools).

Configure a target named `app` with `adapter: sdk` and the application's ordinary
`argv` (the application starts itself; `aw run` does not launch `adapter: sdk`):

```yaml
agents:
  app:
    adapter: sdk
    argv: [/usr/bin/env, python3, /absolute/path/to/agent.py]
```

Start the AW service with the complete `aw.yaml`. Set `AW_SOCKET` in the
application environment to the printed semantic endpoint, `io.sock`. Use
`aw.sock` for CLI management. Deployment Descriptors select `io.sock` automatically.

```bash
aw service serve --config /absolute/aw.yaml
```

For any custom Node.js/TypeScript or Python Agent, install only the core SDK
package and use `LanguageSource` (`@anolisa/aw-sdk/sources` or `aw_sdk.sources`)
to instrument input and tool methods with zero Rust Adapter code:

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

Behavioral contract of the language-level Source Runtime (`@anolisa/aw-sdk/sources`
and `aw_sdk.sources`):

- Create a source with `LanguageSource.create(...)` in either language, building
  canonical `aw-hook-source/v1` capabilities and route confirmation (`availability`
  supports both `required` and `native_fallback`).
- Open one session per request (`source.withSession(...)` / `source.session(...)`
  in TypeScript; `async with source.session(...)` in Python) owning one
  `Admission` and immutable `Task`. Narrowed session event lists cannot skip
  admitted Task routes (`source_route_coverage_incomplete`).
- To observe compaction, add `compact.before` to the Source events and configure
  an `observe` step with `on_error: report`. Once the application selects content,
  call `await session.compactBefore("automatic")` in TypeScript or
  `await session.compact_before("automatic")` in Python before the first fold or
  summary. Use `manual` or `unknown` when appropriate. Each call
  generates an ID by default. If delivery may repeat, supply the same ID
  from the first call (`id` in TypeScript, `operation_id` in Python).
  The call waits within the event budget and returns no veto. Handle delivery errors
  at the callback boundary so compaction can continue. The [Provider event](../providers/protocol.md)
  carries attempt metadata and an empty `native` object. To share an authorized
  snapshot before changing history, pass `context={"scope": "history", "messages": history}`
  in Python or `{context: {scope: "history", messages: history}}` as the TypeScript
  options. Set `include_compaction_context: true` on the receiving Provider binding.
  Use `selected` for a subset. A later cancellation
  or failure can leave history unchanged.
- Wrap callables or patch object methods with `session.wrapInput`,
  `session.wrapTool`, `session.wrapInputStream` / `session.wrapToolStream`, and
  `session.instrument` in TypeScript, or `session.wrap_input`,
  `session.wrap_tool`, and `session.instrument` in Python. Blocked `input.submit`
  and `tool.before` calls raise `SourceDenied` before native execution.
  Input and tool wrappers deep-copy plain JSON arguments before admission and
  use those copies for extraction and native execution, including the first
  stream read. For class instances or other application-specific arguments,
  supply `snapshotArg` (TypeScript) or `snapshot_arg` (Python). It must return a
  separate argument of the expected native type and copy all mutable input the
  callable reads, including during iteration. For example, a request containing
  only a text field can use `snapshotArg: req => new RequestData(req.text)`.
  An argument that needs a copy raises `source_input_snapshot_required` when
  the callback is absent or returns the original object.
  Set the callback in the method's `toolMethods` or `tool_methods` options
  when using instrumentation. Python also accepts `snapshot_arg` on
  `instrument` as a default for its methods. Custom tool input extractors
  should read the copied arguments and include every field that policy needs to
  check. The SDK rechecks that projection before dispatch.
- For direct iteration in TypeScript, use `wrapInputStream`, `wrapToolStream`
  or `{ stream: true }` with either a generator declaration or a factory. With
  implicit detection, a native async generator returns an iterator and an
  ordinary factory returns a Promise. Their TypeScript call signatures can be
  identical, so `await wrapped(...args)` handles either return shape. Select an
  explicit stream wrapper when a factory needs SDK-managed stream cleanup or
  tool result collection.
- A Task with an admitted `tool.after` route collects stream items up to
  `maxStreamItems` / `max_stream_items`. When `extractResult` / `extract_result`
  is set, it receives the collected native chunks (with plain JSON chunks copied
  before yielding). A before-only Task or a Task in native
  fallback passes through native results and stream items. Errors in result
  extraction, normalization or collection carry `toolExecuted` / `tool_executed`.
- Synchronous wrapped callables execute on the event loop thread; use `async`
  callables or offload blocking work (such as `asyncio.to_thread` in Python) so
  cancellation, concurrent sessions and `close` timeouts remain responsive.
- Session close stops active streams and waits for admitted native calls,
  in-flight `submit` / `beforeTool` / `before_tool` checks and
  their `tool.after` observations before restoring patched methods and releasing
  the Task. Python cancels the pending native read. In Node, pass `session.signal`
  to blocking native reads. For caller cancellation, combine it with the caller's
  signal using `AbortSignal.any` and pass that signal to both the read and
  `extractSignal`. The SDK preserves direct `AbortSignal` arguments by reference.
  If pending work exceeds the close timeout (defaulting to the session timeout,
  or overridden per call with `{ timeoutMs }` / `timeout_ms`), close reports
  `source_close_pending` while keeping patched methods and the Task in place as
  work drains. Unblock the native work and await close again, including
  `source.close()` if the source owns the Instance. After cancellation, session
  close releases the Task and reports native cleanup failures, including those
  from in-flight reads or stream factories. Once `source.close()` starts, all
  existing sessions close concurrently and new sessions fail with `source_closed`.
  Retrying a timed-out Source close also reports a native cleanup failure that
  occurred between attempts.
- One method on a given object instance may be instrumented by only one active
  `SourceSession` at a time (`source_already_instrumented`); create per-request
  object instances or wrap functions directly when serving concurrent sessions.

### Rewrites and fault withholding (`replace_input`, `replace_result`, `withhold_result`)

Opt in per `LanguageSource` to keep existing observe/block callers unchanged:

- Pass `replaceInput: true`, `replaceResult: true`, and/or `withholdResult: true`
  to `LanguageSource.create(...)` in TypeScript (or `replace_input=True`,
  `replace_result=True`, `withhold_result=True` in Python). Route confirmation
  rejects any policy step whose effect or `withhold_result` failure action was
  not declared.
- **`replace_input`**: When a `tool.before` Provider returns approved revised
  arguments, `wrapTool` / `wrap_tool` rebuilds plain JSON dict/object arguments
  safely (or calls optional `applyInput` / `apply_input` for custom argument
  shapes) and re-verifies the projected input before native execution. Shapes
  that cannot be rebuilt safely fail closed with `source_input_replace_unsupported`
  rather than silently discarding the rewrite.
- **`replace_result`, `withhold_result` and strict output isolation**: When
  `tool.after` returns a replacement, `wrapTool` / `wrap_tool` replaces string
  or plain structured text envelopes (or calls optional `applyResult` /
  `apply_result`); unsupported shapes fail with `source_result_replace_unsupported`.
  On strict-after routes (`replace_result` or `on_error: withhold_result`):
  - Without `extractResult` / `extract_result`, the SDK only accepts strict
    plain JSON values (in TypeScript, dense plain arrays with no extra named,
    non-enumerable, symbol, or accessor properties, and plain objects with
    enumerable string data properties; a top-level `undefined` return from a
    non-streaming TypeScript tool is preserved as `undefined` on delivery while
    projected as `null` in the audited `tool.after` payload, whereas `undefined`
    inside objects/arrays or in stream chunks is rejected) and delivers a
    detached copy of the **exact audited JSON value**. Opaque custom types,
    sparse arrays, arrays with extra properties, and unbuffered lazy
    iterators/generators fail closed (`source_result_isolation_required` or
    `source_stream_withhold_requires_buffering`).
  - With `extractResult` / `extract_result`, AW evaluates the extractor once
    on an isolated copy and audits the normalized JSON projection it returns.
    On non-streaming strict routes, opaque non-JSON objects still fail closed
    unless the caller also provides `snapshotResult` / `snapshot_result` to
    detach the native value; in that case AW audits the extracted projection
    rather than opaque native fields.
  - When a required `tool.after` check fails under `on_error: withhold_result`,
    the SDK raises `SourceResultWithheld` (`toolExecuted` / `tool_executed = true`)
    and never returns unchecked output. Under `on_error: report`, audited
    recoverable Provider faults on `tool.after` are recorded and allow the
    checked original result through, while Scope/RPC/cancellation/audit faults
    remain fail-closed.
- **Honest streaming boundary and unified byte budget**: Unbuffered streaming
  tools cannot recall chunks already yielded to callers. When `tool.after`
  admits `replace_result` or `on_error: withhold_result`, an unbuffered stream
  (async generator or sync generator/iterator) fails before starting the native
  generator with `source_stream_withhold_requires_buffering`. Set
  `bufferStream: true` / `buffer_stream=True` to buffer isolated strict plain
  JSON chunk snapshots up to both `maxStreamItems` / `max_stream_items` and
  `maxStreamBytes` / `max_stream_bytes` (default `1048576` bytes). This byte
  budget applies only to buffered streams (ordinary non-streaming tool results
  do not use `maxStreamBytes` / `max_stream_bytes`) and is metered in compact
  UTF-8 JSON (`JSON.stringify` in TypeScript; `separators=(",", ":")`,
  `ensure_ascii=False` in Python; wire RPC framing may be larger when ASCII
  escapes are used). Strict stream buffering rejects unmeterably opaque custom
  types (`source_result_isolation_required`) even when `extractResult` /
  `extract_result` or `snapshotResult` / `snapshot_result` is configured, and
  enforces `maxStreamBytes` / `max_stream_bytes` on both the buffered chunk
  snapshot array (including `[]` at 2 bytes for an empty stream) and the
  single-evaluated audited `tool.after` payload (including after
  `extractResult` / `extract_result`). Overflow or withholding closes the
  underlying iterator and yields zero chunks.

See the [TypeScript Source example](../../../../../src/aw/sdk/typescript/examples/language-source.mjs)
and [Python Source example](../../../../../src/aw/sdk/python/examples/language_source.py).

For low-level direct callbacks, use the
[TypeScript example](../../../../../src/aw/sdk/typescript/examples/application.mjs)
or [Python example](../../../../../src/aw/sdk/python/examples/application.py), set
`AW_SOCKET` to its semantic socket, and install the matching core language package.
The examples perform one tool call, adopt a before-hook block, emit the resulting
observation and release their task. The configured policy determines the decision.

Declare only the installed semantic boundaries, using `version: aw-hook-source/v1`
and `entrypoint: application`. `install(routes)` confirms every requested route
before Ready. `task.emit` returns a decision plus coverage for each callback. Applications adopt `block` before
native execution, preserve native permission checks and close tasks after work
has drained. Exact fields and supported effects are in the
[semantic ingress contract](../../../../../src/aw/docs/design/en/runtime/native-sdk.md#shared-semantic-ingress).

A native Hook or language instrumentation source can feed these same callbacks.
Automatic Source discovery and coverage selection remain planned. Adding an
application with these semantics needs only the core SDK and no framework-specific
Rust Adapter. For richer native effects, install the optional framework adapter
packages below and see the [Python/QwenPaw guide](python-sdk.md).

### Check each model send

With matching SDK and Service builds, explicitly include `model.before_request`
in the events passed to `LanguageSource.create`. The application owns the final
send and every retry. Keep a unique request ID per logical inference within
a session, number its attempts from 1, and check the effective model again on
fallback. Supply `turn_id` or `turnId` only when known.

For mandatory checks, set `availability` to `required` so the application
requires a reachable Service. Bind an active policy that can block the send,
such as the [`admission: enforce` example](../../../../../providers/model-policy/README.md).
In a full configuration, include `block` in the step's effects and set
`on_error: block` for every mandatory check. Even with a required event,
`checked` and `continue` can also mean that the step only observed the request
or that AW recorded a recoverable Provider failure under `on_error: report`.

With that policy in place, check the final serialized body after all edits.
In Python, pass the same immutable `bytes` to the SDK and the sender.

```python
result = await session.before_model_request(
    request_id=request_id, attempt=attempt, model=model, api="responses", body=body
)
if result["coverage"] == "checked" and result["decision"] == "continue":
    await send(body)
```

In TypeScript, keep the serialized UTF-8 JSON string immutable through the send.

```typescript
const result = await session.beforeModelRequest({
  requestId, attempt, model, api: "responses", body, signal,
});
signal?.throwIfAborted();
if (result.coverage === "checked" && result.decision === "continue") {
  await send(body, signal);
}
```

Handle a denial as terminal for this attempt. Disable transparent retries and
redirects below the check or place the check inside their dispatch loop.
The SDK computes SHA-256 locally. Only [model metadata](../providers/protocol.md#model-sends-and-context-compaction)
goes to AW. A generic function Profile cannot infer this boundary from a
request object. Built-in Agent adapters require separate verification.

## Install and connect

Install the core candidate tarball (and only the optional framework adapter
tarball your application uses) in the application directory:

```bash
npm install /absolute/artifacts/anolisa-aw-sdk-0.2.4.tgz
# Optional framework adapters (install only when needed):
npm install /absolute/artifacts/anolisa-aw-sdk-qoder-0.2.4.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-pi-0.2.4.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-deepseek-harness-0.2.4.tgz
npm install /absolute/artifacts/anolisa-aw-sdk-openclaw-0.2.4.tgz
```

Use an absolute socket path in a private directory owned by the application
user. Run AW under that same user with the complete configuration containing
`agents.qoder.adapter: qoder-sdk`. For `native_fallback`, set `required: false`
on every enabled event applicable to this target; explicit Provider denials still apply. Start the service
independently with `aw service serve --config /absolute/aw.yaml` and select the
socket reported by that service. The SDK never starts a service or an Agent.

The installed `@anolisa/aw-sdk-qoder` package includes `examples/qoder.mjs` using
the configuration-driven bridge.
For explicit lifecycle control, Keep the native application's authentication, daemon, model,
permissions, setting sources and Hooks. Pass its existing options to
`qoderOptions(task, options)`, then create the native Query and immediately
`bind(query)` on the returned integration. Every Query needs its own task; close
the Query before closing the task. Close the Instance when the application exits.
Do not combine this integration with the existing AW Query factory on one Query.

Construct `Instance` with an explicit endpoint, target and availability.
`@anolisa/aw-sdk-qoder` exports `qoderProfile` for descriptor loading,
`qoderCapabilities(inputEnabled, sessionStartEnabled)` for registration and
`qoderInstallRoutes(routes, inputEnabled, sessionStartEnabled)` to validate the negotiated routes in
`install(routes)`. For a WarmQuery, create an `Admission` for each entry, pass it
and the native options to `qoderOptions` before startup, and bind the Query when
that entry is consumed. Use the same configured startup flags when wiring callbacks
and registering capabilities. The `install(routes)` callback runs on registration
and again for each task's policy snapshot. Confirm only routes that the
application wires. `cwd` and `environment` default to the application values.
Pass the native Query directory and copied environment in the task or Admission
options when they differ.
Ready records the application's installation acknowledgement; it does not prove
that each future Query has installed Hooks or adopted returned effects.

`await instance.connect()` performs one bounded connection attempt. It returns
`false` only for native-fallback transport absence or an unfinished registration.
Call `instance.start()` to enable a single background reconnect loop; inspect
`state` and `lastError` for readiness or known errors. `await instance.stop()` stops reconnection;
`close()` also releases this application's Scopes and registration. These calls
do not stop the shared Service or the native daemon.

## Observe Gemini CLI sessions

With Node.js 22 or newer on Linux, install the core tarball built from this
revision. The [Gemini CLI example](../../../../../src/aw/sdk/typescript/examples/gemini-session.mjs)
uses the existing SDK target `app` with `adapter: sdk`. Start a local AW Service
configured with `session.start` and `session.end` steps that use only
`effects: [observe]` and `on_error: report`.

For Gemini CLI 0.73.0, merge these entries into the `hooks` object in
`~/.gemini/settings.json`. Keep existing entries and replace the example paths
with the installed script and the Service socket. Use absolute paths.

```json
{
  "hooks": {
    "SessionStart": [{
      "hooks": [{
        "type": "command",
        "command": "node /absolute/project/node_modules/@anolisa/aw-sdk/examples/gemini-session.mjs /absolute/state/aw.sock"
      }]
    }],
    "SessionEnd": [{
      "hooks": [{
        "type": "command",
        "command": "node /absolute/project/node_modules/@anolisa/aw-sdk/examples/gemini-session.mjs /absolute/state/aw.sock"
      }]
    }]
  }
}
```

Run one non-interactive prompt and let Gemini CLI exit normally. In the
observer, check that both events share the native `session_id` and the end
event has `native.reason` set to `exit`. Each callback starts Node and opens a
separate SDK task. The example forwards the session ID and optional end reason
only. It never reads the transcript or derives an end event from process exit.

The command accepts at most 1 MiB on stdin. Missing native IDs, invalid input
and connection errors produce a generic diagnostic and exit code 1. A missing
callback leaves a gap in observations. To stop forwarding, remove these two
command entries and restart Gemini CLI.

## Observe Antigravity CLI tool requests

On Linux with Node.js 22 or newer, install the core tarball built from this
revision. The [Antigravity CLI example](../../../../../src/aw/sdk/typescript/examples/antigravity-pre-tool.mjs)
requires a local AW Service with target `app`, `adapter: sdk` and a
`tool.before` step using `effects: [observe]` and `on_error: report`.
Choose a trusted observer because it receives tool arguments, including paths.

For Antigravity CLI 1.5.25, merge this entry into `~/.gemini/config/hooks.json`.
Keep the matcher narrow and substitute absolute paths for the installed script
and the Service socket.

```json
{
  "aw-read": {
    "PreToolUse": [{
      "matcher": "read_file",
      "hooks": [{
        "type": "command",
        "command": "node /absolute/project/node_modules/@anolisa/aw-sdk/examples/antigravity-pre-tool.mjs /absolute/state/aw.sock"
      }]
    }]
  }
}
```

Ask the CLI to read a sample file. For each matching request, check the
observer for `tool.before` with the original tool name and arguments.
`session_id` comes from `conversationId` and `tool.call_id` from `toolCall.id`.
The example omits the prompt and transcript path. The event records a proposed
call. Antigravity CLI still handles permissions, execution and the result.

Each match starts Node and opens one SDK task. The command accepts at most
1 MiB on stdin. Invalid callbacks, unavailable sockets and routes requiring
control produce a generic diagnostic and exit code 1. Use this example for
observation only. Remove the `aw-read` entry and restart the CLI to stop
forwarding.

## Availability and task ownership

| Mode | Service absent or connection lost | Explicit error or denial |
| --- | --- | --- |
| `required` | Reject the operation | Preserve the failure or denial |
| `native_fallback` | Return neutral AW callbacks after bounded detection | Preserve the failure or denial |

`timeoutMs` defaults to 1000 ms for lifecycle RPCs. Callback RPCs allow at least
the admitted event budget plus 1000 ms for transport; Service retains the shared
event deadline across ordered steps. The first transport failure retires the
connection. In `native_fallback`, its active tasks remain in fallback and later
callbacks return immediately. In `required`, those tasks remain failed and new
protected tasks are rejected until recovery. Background reconnection retries
transport unavailability in both modes; explicit protocol/configuration errors
stop it. Reconnection registers and confirms Ready for new tasks only. No callback, tool or uncertain Provider invocation is replayed.
Already adopted input/result changes remain part of the native task.

Pass `AbortSignal` to `instance.task({signal})` or `task.invoke`. User cancellation
remains cancellation. Protocol mismatch, malformed input, configuration rejection,
and remote deadline errors remain errors. Qoder before-hook failures deny the
tool. The [public Qoder bridge](#configuration-driven-qoder-integration) handles
Post failures per call. The low-level `integration.failure` exposes a fixed
callback diagnostic. The bridge does not interrupt the Query or throw that
diagnostic at the end of iteration.

When the Service remains reachable, failed or cancelled callback RPCs drain
their event before propagating the error.
If native code stops between ordered steps, call
`await task.closeEvent(hook, originalPayload)` for that event. Cleanup uses the
original Scope and an independent bounded request, even when the caller's signal
is aborted. A successful close preserves the Task and prevents late steps from
reopening that event. Completed events retain Service automatic retirement.


## Cooperative attach and detach

An application can publish its installed SDK support with `instance.listen()`.
It may start before AW. Once the configured Service is available, discovery lists
the application; it remains detached until requested. Use
`instance.listen({automatic: true})` for automatic registration plus CLI control.
Choose either `start()` or `listen()` as the background owner; await `stop()`
before starting another listener. Both attach modes
use the same registration and Ready path. Direct `connect()` remains available
for explicit application startup before enabling the listener.

From a terminal under the same application user, select the exact
`application_id` returned by the first command:

```bash
AW_MANAGEMENT_SOCKET=/absolute/private/aw.sock
aw instance list --socket "$AW_MANAGEMENT_SOCKET"
AW_SDK_INSTANCE=application_id_from_list
aw connect --socket "$AW_MANAGEMENT_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
aw disconnect --socket "$AW_MANAGEMENT_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
```

The result reaches `completed` only after the application confirms Ready or
releases its idle registration. Running tasks reject detach with
`sdk_control_busy`; finish them and retry. The selected instance stays detached
through Service recovery until another attach. Existing fallback tasks stay
native; only new tasks use a recovered registration. Detach leaves the native
application and Service running. `await instance.stop()` withdraws discovery and stops polling;
`close()` additionally releases owned tasks and registration.

Two instances in one PID have distinct IDs. Service restart changes discovery
IDs; list again before selecting. An application without an active SDK listener
cannot be attached. The private socket accepts only the Service user and the
application must acknowledge with its authenticated PID/start time. The CLI
cannot alter the application's availability mode or install Hooks remotely.

`--timeout-ms` defaults to 5000 and accepts 100–30000. A timeout or interrupted
CLI leaves confirmation unknown; inspect `instance list` before another action.
The retained request expires at its Service deadline and late Ready cannot
activate that request. List includes the latest request outcome and connected
registration; general `aw service status` also reports SDK readiness and owner.

## Verified coverage

The Qoder integration uses public `UserPromptSubmit`, `PreToolUse`,
`PostToolUse` and `PostToolUseFailure` callbacks. It preserves existing Hook
groups and appends AW callbacks. The Worker may schedule groups concurrently,
so native observers can still see the original result. Verify the combination
if another Hook also returns an output replacement. For a tool selected by a Before policy, the public bridge rejects an application
`PreToolUse` Hook’s `updatedInput`. Native permission handling can still change
arguments after the public Hook boundary.
SDK 1.0.56 / Worker 1.1.78 acceptance covers real Bash execution, native Hook
coexistence, AW loss during a Query, recovery for a new task and exactly-once
side effects, plus AW and native denials with no tool side effect. The same SDK
and Worker versions adopt a replaced Bash result in the WarmQuery tool event and
the next model turn while an existing native Post Hook sees the original output.
The package does not import Qoder at its root or access private binding files. Other framework versions negotiate their declared capabilities;
native acceptance remains version-specific.

The resident `aw run` path retains its broader managed MCP, credential and
pinned Worker integration. This public-Hook SDK does not yet provide those
additional managed seams. Keep native MCP configuration in the application's
options. Skill checks use the canonical Adapter resolver and require its native
query interfaces. Input rewriting and Skill/MCP combinations require their own native acceptance
before business rollout.

See the [SDK protocol](../../../../../src/aw/docs/design/en/runtime/native-sdk.md)
for ownership and wire contracts and the
[Qoder guide](../agents/qoder-sdk.md) for the existing required entrypoint.
