# AW TypeScript SDK

`@anolisa/aw-sdk/profile-source` applies an
`aw-instrumentation-profile/v1alpha1` document to JavaScript SDK exports and
class methods on Linux with Node.js 22 or later.

## Bind a profile to AW

```js
import { readFile } from "node:fs/promises";
import { ProfileSource } from "@anolisa/aw-sdk/profile-source";

const document = await readFile("/opt/app/app-profile.json");
const source = await ProfileSource.probe(document, {
  resolveFrom: "/opt/app/server.mjs",
});
source.install();
await source.verify();
await source.activate({
  endpoint: "/run/user/1000/aw/io.sock",
  target: "my-app",
});

try {
  const { run } = await import("./application.mjs");
  await run();
} finally {
  await source.teardown(5000);
}
```

Set `cooperative: true` on activation to wait for the existing
`aw connect --sdk-pid` control path. Pass `descriptorFile` and `configFile` to
bind through a trusted SDK deployment descriptor. For a custom deployment,
pass the original profile bytes to `probe()` so registration can match the
descriptor's file digest.

When a package has separate builds, verification loads the import entry if
available. The SDK checks a separate require entry when loaded. Both builds
must match the pin if used. An ESM cycle can save a function reference during
initialization. Calling it before the wrapper is installed fails immediately.

Call `SourceSession.compactBefore` explicitly after selecting history for compaction.
ProfileSource supports `session.start`, `input.submit`, `tool.before`,
`tool.after`, `turn.stop`, and `session.end`. Negotiation uses the effects
supported by all targets for an event and the existing SDK payload format.
The SDK rejects a `turn.stop.output` mapping during probe because the SDK
callback carries turn identity and reason. A routed `tool.before` checks its
input at native dispatch, after all Hook waits. Argument-backed prompts and
inputs use detached field paths, preserving the native text or JSON encoding
and null-prototype dictionaries. Rebuilding an array path preserves its array
prototype and own descriptors without running the subclass constructor. Map these fields to arguments when an
asynchronous call needs isolation from a mutable receiver.
A target can extract its session and turn identities from each call.
`resolveSessionId` and `sessionStorage` can supply a session ID when the field
has no value. Synchronous calls keep their return type and wait for policy on
an SDK worker thread. Iterator result replacement and withholding use the
profile's bounded buffer when the Scope routes `tool.after`. With that route
disabled, the wrapper delivers each native chunk as it arrives.

## Bind a tool to its host session

For an application-owned async tool, run the packaged example from the trusted
application install on Linux with Node 24 and `aw` on PATH. Select the exported
function and where its host supplies the session. This example expects a
require-compatible package with a top-level named export, tool input in
`arg.0` and the native call ID in `arg.2`. If the package has separate
`require` and `import` entry points, both must expose the selected function
with the same code fingerprint. Preparation checks this in a fresh Node process.

```sh
prepare=node_modules/@anolisa/aw-sdk/examples/session-tool/prepare.mjs
node "$prepare" 'app-tools#readArtifact' arg.1
```

This produces a private release directory, `.aw-session-tool`, for metadata
auditing with zero Providers. The preparer pins the installed package version,
function and profile bytes, compiles the descriptor and writes the strict
preload bootstrap. Prepare once from the approved app release. An existing
directory is preserved. Use `--out DIR` to prepare another deployment.

To allow session A only, append `--allow-session A` at preparation. To also
scan tool inputs, add `--sec-core /path/to/aw-provider-sec-core`. These options
are independent. The session rule requires `/usr/bin/jq`. The scanner uses
the existing root-owned V2 daemon socket at `/run/agent-sec-core/daemon.sock`;
`--socket PATH` selects a different endpoint.

For a deployment with checks, the example writes an `aw/v1alpha2` short policy
and its private deployment binding. The scanner uses the bound `scan_tool_input`
operation. For audit alone it emits the explicit empty-step SDK Hook, because
an empty short policy subscribes to no Hooks. Start the service and application
from the same release directory settings:

```sh
# Service terminal (from the application directory)
d="$PWD/.aw-session-tool"
aw service serve --config "$d/aw.yaml" --state-dir "$d/state"

# Application terminal (from the application directory)
AW_PROFILE_BOOTSTRAP="$PWD/.aw-session-tool/bootstrap.json" \
  node --import @anolisa/aw-sdk/profile-preload app.mjs
```

The example sets `requireSessionField: true`. An active wrapper binds the
host-owned string at entry and checks it before native dispatch. Keep the
session outside model-controlled inputs. The selected JS export defines the
enforcement boundary. For another signature, use a custom Profile and its
private bootstrap as described above.

The [Pi acceptance](../../tests/pi_session_read.mjs) runs these entrypoints
against Pi SDK 1.5.2. Build this SDK first (`npm run build`), set
`AW_TEST_BINARY` to the AW executable and `PI_SDK_ENTRY` to the installed Pi
ESM entry. Run `node src/aw/tests/pi_session_read.mjs --audit-only` from the
repository root. For the combined case, set `AW_SEC_CORE_PROVIDER` and
`AGENT_SEC_DAEMON_SOCKET` to the production Provider and test daemon socket,
then run the same command without `--audit-only`.

## Install before application imports

Set `NODE_OPTIONS="--import @anolisa/aw-sdk/profile-preload"` and set
`AW_PROFILE_BOOTSTRAP` to an absolute path. The bootstrap file must be owned by
the application UID, have mode `0600` or `0400`, and fit within 1 MiB. Use paths
without symbolic links. The JSON object contains `profile`, optional probe
settings `resolveFrom` and `availability`, and activation fields such as
`endpoint` and `target`. Omit the activation fields to install and verify only. The
preload consumes `AW_PROFILE_BOOTSTRAP` and removes its own import option so
child Node processes inherit the application's other startup options.

Module-level ESM exports must be intercepted before application import.
Same-package ESM imports of custom targets use the guarded export. Builtin
profiles keep native same-package ESM bindings, including cycles.
`require()` matches the resolved file against both entrypoints, including
package aliases. If the SDK cannot guard the raw export, the load fails.
Use ESM `import` for those targets.

For nested ESM targets such as `tools.run`, keep the exported owner stable
while attached. Registration and cooperative attachment recheck the current
export. Replacing the owner after attachment can expose an unwrapped function.
Restart to bind the new owner.
Writable CJS path segments need configurable data properties. Ordinary
assignments validate the replacement owner and install its method guards before
publishing it. A failed assignment restores the candidate’s original properties.
Use `guard.bind(...)` when assigning a bound method. The destination checks
the effective receiver and arguments, including pre-bound arguments. A borrowed
intrinsic bind produces an opaque callable, which the setter rejects because
its underlying target cannot be verified. A setter preserves a receiver's
existing read-only property. When explicitly invoked via the prototype with
`Reflect.set`, JavaScript reports accessor invocation as successful even if
the receiver cannot be written. Descriptor redefinition and deletion are outside
this binding contract. Earlier
references to a native function and calls through an SDK's internal bindings
can bypass its exported boundary. After teardown, calls through an existing
ESM facade forward to the current native function. The forwarding function has
its own identity. Static field lookup and enumeration follow the current class.
An active guard takes its callable or constructor shape from the native export
at installation. JavaScript fixes that shape for the life of the reference.
The facade for a live export or a callable with a locked own method reports
its descriptors as configurable and must
stay extensible so a replacement export can expose a different set of keys.
A separately cached required-mode guard still rejects calls. An async iterator enters its Scope on the first
`next()`. An admitted stream keeps the Scope open until it completes, exits,
or is cancelled. If required cleanup exceeds the
deadline, teardown reports `source_cleanup_unconfirmed` and cached wrappers
continue to reject calls.

In a cooperative profile that uses a Worker, asynchronous calls return after
the policy decision. The SDK tracks Scope release in the background. A release
failure preserves the call result, error, or cancellation. Await
`source.teardown(timeoutMs)` if you need confirmation. Each caller has its own
wait limit. Background cleanup alone does not keep Node.js running.
