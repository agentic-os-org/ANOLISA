# Pi SDK adapter

[中文版](../../zh/adapters/pi-adapter.md)

Explicit resident mode is described in [Resident SDK lifecycle](resident-sdk.md).
The task-worker mode below retains its original one-worker lifecycle and failure policy.

The Pi adapter supports the public Coding Agent/Core SDKs
`@earendil-works/pi-coding-agent` and `@earendil-works/pi-agent-core`,
with Node.js >=22.19.0 on Linux. Its entrypoint is `sdk`: one AW-owned foreground
worker imports an application factory. Public factory, input submission and
strict output acceptance covered all 24 published matching SDK pairs from
0.84.2 through 1.5.2 with the package conditions in the Pi integration guide.
Other releases must retain the Agent/AgentSession and tool lifecycle interfaces.
The native Pi CLI is outside this contract.

In an application-owned `runPiWorker`, the local prompt lifetime and the remote
Task ledger are independent. A failed admission leaves the session without a
policy. Tool calls then fail before execution, and configured input submission
checks still gate prompts. A failed watch, registration or drain retires that
attachment. An admitted session keeps its own selectors for unrelated calls.
For a result-only policy the bridge tracks the native call identity and snapshots
the effective arguments after native preparation. Approval and input policies retain
their own argument checks.
Release faults cannot replace completed replies or worker exceptions. Native
cancellation and disposal retain their existing semantics. The next factory
session can attach after recovery. A session spans multiple prompts, so the
bridge never installs another revision midway through that session.

The cooperative `pi-worker-approvals` profile verifies streamed and final Responses argument text
against the model call and Pi's validated arguments. The existing built-in tool
identity and native permission checks precede the shared Service approval wait.
The execution Scope checks the call during polling and again before adopting
a terminal launcher rewrite. See [single-use Bash approvals](../../../../../../docs/developer-guide/en/aw/agents/pi.md#single-use-bash-approvals).

## Factory and lifecycle

`spec.agents.<target>.argv` is `[node, /absolute/application.mjs, ...arguments]`.
AW verifies installed package metadata and the fixed import entrypoints through
Node's standard `node_modules` resolution paths, without importing the application
or running its factory during preflight. Coding Agent's actual Core dependency
is resolved from the Coding Agent installation, including a nested dependency.
Yarn PnP and alternate package layouts are not supported. Runtime imports use
the same verified paths and require a real `AgentSession` and Core `Agent`.
Metadata and readiness are same-user installation evidence, not attestation.

The application exports `createSession({sdk,args,...options})`, returning the
public `createAgentSession` result, and `run(session,{args,createSession})`.
The worker waits for the application factory, composes the installed callbacks,
writes a protected PID/token receipt, and waits for `run`. Replacement sessions
for new/resume/fork/import must use the supplied `createSession` common factory;
it re-applies composition after each application factory invocation. Configure
business callbacks before returning from `createSession`. While managed, the two
callback properties reject assignment, deletion and redefinition, including inside
`run` and on replacement sessions; catching an assignment error leaves AW installed.
Disposal restores callback values and permits assignment again. Guard descriptors
remain for the Agent's lifetime; rebinding requires a fresh factory result. Direct
SDK factories or separately started processes bypass this managed boundary.
The worker releases installed callbacks and disposes its sessions on exit;
AW releases the binding and removes its generated files. The shared daemon and
durable journal remain until explicitly stopped/removed.

## Model requests

The Pi 1.3.0 worker verifies the application export against the installed
public Chat Completions functions and checks each session's stream identity.
The existing producer wraps a per-stream fetch callback. Each attempt hashes
the serialized UTF-8 body after payload callbacks and sends the shared model
envelope through its active Scope. A non-retryable local HTTP error stops a
denied send. Cancellation and execution ownership are checked again before
dispatch. Each independent stream has its own request ID and attempt counter.
Only `pi-worker-model` registers the cooperative capability. The parser flags
configured model checks so unattached ordinary workers cannot run a prompt
before Service admission. Startup selectors cover only tools. The model worker
requires an active, acknowledged Task for every prompt, even when the startup
tool table is present and empty.

## User submission boundary

Configured `input.submit` requires `runWorker`; a legacy `run` application fails
before its factory executes. The resident wrapper begins one execution, assigns a
monotonic AW turn sequence and reads the native session ID. `submission::normalize` emits
`input.text`, `session_id` and `turn_id` without a synthetic tool call. All input
steps reuse the admitted task routes and shared event budget; the tool invocation
ledger is unchanged. A denied or failed blocking check drains the execution and
allows another prompt. Report faults continue with the original text. Input events
use the Service's sequenced submission ledger. Every check acknowledges input
closure before dispatch or recovery, reclaiming its details without allowing replay.
The 1,024-entry bound applies to active inputs, not lifetime submissions.

The supported boundary is literal interactive text passed to `session.prompt`.
`input`, `context` and `before_provider_request` extension handlers, media,
queued/alternate ingress and expanded slash
commands are rejected before native prompt execution. The guarded `agent.prompt`
checks that Pi's final user projection equals the scanned text. Context and payload
handlers run after this boundary, so their presence is rejected both before and
after the asynchronous scan. `agent.continue`
remains available only inside that authorized execution. Tool results, model
continuations and retries do not become input events. See the
[Pi integration guide](../../../../../../docs/developer-guide/en/aw/agents/pi.md#check-user-submissions)
for supported options and lifecycle calls.

Direct Agent callbacks also run after the prompt guard. The boundary wraps and
fixes `transformContext`, `convertToLlm` and `onPayload`, passing isolated values
and returning isolated results. Message callbacks must preserve the ordered user
content; payload callbacks must preserve the complete provider request. This
covers returned replacements, in-place mutation and retained references. A
violation is retained through native assistant-error conversion and rejects the
outer prompt even when Pi consumes the callback exception. Before invoking the
model stream, AW compares user content with the authorized prompt/history
snapshot again and requires the guarded payload callback.

Abort/dispose fences the scope and cancels the input transport before awaiting
native teardown. The worker joins the pending prompt before releasing the scope;
an unsuccessful cleanup poisons the worker. Scope release reclaims input events
whose callback was interrupted before acknowledgement. Late results cannot cross
the scope/execution checks into model transport. Ordinary policy denial leaves
the native session untouched, allowing the next prompt after drain.

## Tool semantics

Each factory must use the canonical AW binding path as its tool directory.
Pi retains the supplied path for execution, so a symlink alias is rejected.
Pi exposes this directory through the SDK extension context. A resident task
also checks its session manager directory. For a terminal handoff the bridge
checks the tool selected for this turn against the current registry and its
built-in origin. SDK and extension overrides can choose a different directory.

For a matching logical rewrite, the native before callback checks the revised
arguments. For a matching terminal handoff, it checks the original arguments
before AW runs the Provider steps. In both cases the callback receives a copy.
Changing its value blocks execution. AW writes the accepted arguments into the
object Pi will pass to the tool. For other tools the native callback runs first
and AW sees any in-place argument normalization. AW denial returns
`{block:true,reason}`. Pi skips execution and its after callback. Unknown tools, argument validation
errors, early abort and native before failures also skip after. Tool exceptions
reach after with `isError:true`. A `block` response can include the Provider's
retry reason. Pi adds the denied result to the next model context. A model
retry starts a new call through all before checks and native permissions.

The original after callback runs first. AW observes its field-by-field replacement
using Pi's nullish merge semantics, including image normalization, `isError`,
and `structuredContent`. A content override without structured output drops
the stale structured field.
A native callback failure rejects one call. The bridge retires any registered
invocation before Pi continues. Protected results use a fixed error message.

AW after supports `observe` and `replace_result`. Steps execute in configuration
order against the same effective native result: observers and custom Hooks precede
one final structured replacement step. Only that protected step can return
`aw_replacement`. For a successful result with one text block, if
`structuredContent.output` equals the string in `content[0].text`, the adapter
declares both JSON pointers in `result_projection.text_paths`. The bridge checks
that the replacement writes the same string to both fields and preserves the
rest of the scanned JSON. A single text block without a matching output keeps
its text-only projection. A text-only replacement drops stale structured output.

On successful replacement, the bridge installs the complete detached JSON result
on Pi's final event before subscribers receive it, including under `report`.
This preserves checked metadata even when the tool mutates its original result
during the scan. Pi uses the existing tool result message. Tokenless skips media,
multiple blocks and unsuccessful results. Observation and compression cannot
roll back a tool that has already executed.

Each preparation reads the current `sessionManager.getSessionId()`, not the
Agent's provider-cache `sessionId`. Each preparation creates a fresh UUID v4 `invocation_id`, used as the normalized
`tool.call_id` for every before/after step. The model's original `tool_call.id`
remains in `native`; Pi may reuse it in subsequent turns. The captured session,
invocation UUID and argument snapshot remain paired until completion, even if
session identity changes.
The bridge tracks at most 512 in-flight prepared calls and clears entries on
native completion events, including abort paths that skip after.
Pi's sequential preparation and parallel execution schedule is preserved:
after events follow completion order, result messages retain source order.
No global tool lock is added. Legacy task workers retain at most 1024 event
correlations per instance, including closed before/after events. Resident factories
use model-produced identity, active-state reclamation and configurable concurrent
budgets; see [long sessions](resident-sdk.md). A denial before the final configured step explicitly
closes the event without running remaining steps, including native invalid JSON,
nonzero/signal exits and execution failures under `on_error:block`. A failure to
close is reported and never changes a denial into an allow.

A matching shadow opens the event for evaluation without granting approval or replacement authority.
If the arguments exceed the registration limit, the bridge logs the missed evaluation.
The bridge checks both event and step selectors before registering arguments.
An event with no matching steps opens no Service journal. If any step matches,
the Service receives the complete event in order and records individual skips.
When neither tool event applies, it keeps local model and completion identity
and lets the native tool run without sending its arguments to the Service.
The managed CLI limit applies to the complete registration request, including the Scope handle.
Only a local rejection before sending lets the next call reuse the registration sequence.
If only the after event applies and arguments exceed the registration limit,
the tool can still execute. A required result check then withholds the output.
An oversized input that needs a before check blocks that call before execution.

A failed matching replacement discards the whole result even under `report`.
Pi returns a fixed tool error and can continue the same prompt or start another
one in the session. A report-only observer fault preserves native delivery.
Cancellation, invalid execution identity and unconfirmed cleanup still propagate.
SDK cancellation or a local transport limit may terminate the helper before it can acknowledge close;
any already opened event then reaches its original deadline or binding release,
without extending its budget. This differs from an awaited policy denial.

## Strict tool output

Configure `scan_tool_output` with `on_error: withhold_result` to require inspection
before tool data reaches the model or Agent subscribers. This route requires both
Pi packages at the same stable version from 0.84.2 through 1.5.2, inclusive.
All 24 published pairs passed the focused native final-event suite for the
`Agent.processEvents` delivery boundary. Prereleases, mixed package versions
and later releases cannot activate strict output until separately accepted.
On Pi versions with `Agent.processEvents`, AW suppresses `tool_execution_update`
for calls selected by a strict check or a replacement. Other tools retain native streaming. The final event delivers the
adopted result without replaying intermediate chunks.

Before invoking Providers, AW takes a detached JSON snapshot of the effective
result after native callback overrides. Even when a strict check approves the
original text, AW restores the full checked JSON snapshot on Pi's newly
allocated final envelope before dispatch. This covers nullish fallbacks and extra
execute-result fields that Pi otherwise retains.
References held by tools or callbacks cannot change the scanned result during
Provider calls, cleanup or final delivery.

PII risk uses the existing validated text replacement and preserves native status
and metadata. If inspection fails or the retained envelope contains sensitive
fields, the SDK error path discards the entire original result and supplies the
fixed placeholder. The private `aw_withheld` reply comes only from an audited
Provider fault; native Hooks cannot forge it. Invalid execution identity, cancellation and
unconfirmed cleanup still stop managed execution.

## Callback protocol and verification

AW-generated binding/config files remain private to the foreground launch.
Callbacks invoke `aw hook --adapter pi` with literal arguments, bounded stdin,
stdout, stderr and a timeout. Cancellation kills and waits for the callback's
owned process group. Native command output may be empty or a JSON object with
only boolean `block` and optional string `reason`; blocking is valid for
`input.submit` and `tool.before`. Resident submissions invoke the same dialect
through `aw scope --action invoke` with their private task handle.
Native command replies that request approval or modify tool arguments or results are rejected. Nonzero or
signal exits and invalid output use the configured failure action. A native Hook
cannot forge `aw_replacement`; only an admitted final structured replacement step
can emit it through the protected AW configuration.

The default AW gate exercises synthetic launcher contract fixtures. Separate
published-package acceptance exercises the real public factory, real Core loop
and custom tools with a deterministic stream; it uses no model or cloud service.
Its pinned npm lock records package integrity and transitive dependencies:

```bash
cd src/aw
cargo build --locked -p aw-cli --bin aw
mkdir -p target/pi-sdk-validation
cp crates/aw-cli/tests/fixtures/pi/package*.json target/pi-sdk-validation/
npm ci --prefix target/pi-sdk-validation --ignore-scripts --no-audit --no-fund
python3 crates/aw-cli/tests/fixtures/pi/public-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation
```

The script records commands/PIDs/deadlines, validates allowed and denied side
effects, both awaited hook points, tool failure, existing callback mutation and
replacement, two sessions and parallel completion identity, failure policies,
verified durable Audit chains, binding release and socket removal. Keep state
paths short enough for Linux Unix sockets. This is SDK acceptance, not native
CLI, business deployment, model or remote-executor acceptance.

## Tokenless acceptance

Use the same pinned SDK directory and build the actual Tokenless CLI and Providers:

```bash
cargo build --locked --manifest-path ../../providers/tokenless/Cargo.toml
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
cargo build --locked --manifest-path ../tokenless/Cargo.toml \
  --target-dir target/t -p tokenless-cli
python3 crates/aw-cli/tests/fixtures/pi/tokenless-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation \
  --tokenless-provider ../../providers/tokenless/target/debug/aw-provider-tokenless \
  --tokenless-cli target/t/debug/tokenless \
  --sec-core-provider ../../providers/agent-sec-core/target/debug/aw-provider-sec-core
```

This runs the real SDK, AW, Tokenless Provider and Protocol v2 CLI, whose linked
RTK produces the rewrite. The model stream, bash tool and scanner backend are
deterministic fixtures; the test does not execute a suggested shell command. It checks selected
compression reaching model context, a fresh retry passing through sec-core again,
and RTK-owned output remaining unchanged. Both telemetry sinks are disabled and
all state is local to the supplied test root. The eight bridge authority/envelope
boundary cases also run inside the default Rust Pi gate.

## Submission acceptance

```bash
cargo build --locked --manifest-path ../../providers/agent-sec-core/Cargo.toml
python3 crates/aw-cli/tests/fixtures/pi/submission-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation \
  --sec-core-provider ../../providers/agent-sec-core/target/debug/aw-provider-sec-core \
  --output target/pi-submission
```

This runs Pi 1.3.0, AW and the real sec-core Provider against a local HTTP model
and a controlled scanner CLI. It checks original text, risk/PII refusal and recovery,
Provider exit/timeout/invalid output under block/report, input/context/provider-request extension rejection,
alternate ingress, concurrent sessions/prompts, abort/dispose and empty resource
usage. A separate model-endpoint assertion fails if rejected input arrives.
The scanner fixture does not certify sec-core rules or a deployed business image.

```bash
python3 crates/aw-cli/tests/fixtures/pi/strict-smoke.py \
  --aw target/debug/aw --root target/pi-sdk-validation \
  --sec-core-provider ../../providers/agent-sec-core/target/debug/aw-provider-sec-core \
  --output target/pi-strict-output
```

This uses the real SDK, HTTP model transport and sec-core Provider with a controlled
scanner. It checks split sensitive chunks, native events registered before AW,
model requests, retained metadata, tool and callback errors, scanner failures,
cancellation, next prompts and new tasks.
