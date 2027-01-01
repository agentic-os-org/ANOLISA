# Resident SDK lifecycle and long sessions

[中文版](../../zh/adapters/resident-sdk.md)

Pi and Claude SDK retain a client/session
across sequential executions. Independent clients run concurrently in the same
foreground worker. One configuration selects `aw run --config aw.yaml --agent pi`
or `--agent claude`. SYSOM integration stays in the image, startup and common
client/MCP factories; the application owns scheduling, credentials, HTTP/SSE,
business tools and conversation storage. Verified Pi baselines are 0.84.2, 1.3.0 and 1.5.2;
the Claude SDK baseline is
Claude SDK 0.2.88 / bundled CLI 2.1.161; other releases use the same native
factory, transport and lifecycle checks.

Ordinary Qoder SDK Queries, verified with SDK 1.0.56 / Worker 1.1.78, use the same child-scope and
sequenced-invocation service contract. Each Query owns one execution until close;
completed tool identities are retired while the Query remains open. Its
`--reloadable` mode uses a separate request-admission path described below.

## Claude model transport

Claude Python Resident defaults to `relay`. The relay independently binds model-produced tools to
their arguments and checks completion order before sending recognized results upstream. An application
that trusts its pinned CLI and gateway can select native model transport for an individual target.

```yaml
spec:
  agents:
    claude:
      adapter: claude-sdk
      claude_sdk:
        model_transport: direct
```

Direct uses the CLI's effective Messages endpoint, including the configured plaintext authority
grants. Hook admission, native permissions and managed MCP still apply. The CLI owns HTTP handling
and tool-argument validation. AW tracks native tool identities for the current execution and
retires them on native result delivery or execution drain. Direct descriptors require read-only
permissions. Select Relay when policy needs an independent model-side identity or request fence.
Neither resident mode provides strict final-text withholding.

## Runtime ownership

```mermaid
flowchart LR
  Run[aw run: owned host binding] --> Worker[Resident application]
  Worker --> Factory[Common client/session factory]
  Factory --> Scope[Owned client binding]
  Model[Model response] --> Producer[AW identity producer]
  Producer --> SDK[Native SDK tool dispatch]
  SDK --> Hook[PreTool / PostTool / managed MCP]
  Hook --> CLI[Private aw scope transport]
  CLI --> Service[aw-service: active invocations and event leases]
  Service --> Provider[Custom Hook / sec-core / Tokenless]
  Provider --> Hook
  SDK --> Drain[Result adoption and callback drain]
  Drain --> Retire[Retire invocation details]
  Retire --> SDK
```

A binding belongs to a client or Qoder Query. For Pi and Claude, an execution
belongs to one prompt/query response; for Qoder, it spans the Query lifetime.
An invocation belongs to one model-produced tool call. Native IDs can repeat across
executions. AW projects fresh UUIDs before native dispatch, freezes tool name and
arguments, and registers a strictly increasing sequence within the binding.
Matching names or arguments never create an identity at callback arrival.
Input identity compares JSON numbers as finite binary64 values, matching native
JavaScript parsing: `1.0` and `1` match, and integers above `2^53` have native
rounding semantics. Strings, booleans, tool names and structural changes remain
distinct. AW preserves the original tool payload; this comparison does not change
the separate integer-only AW metadata encoding. Tools needing exact large integers
must represent them as strings in their schema.
Pi uses its public model stream and the produced tool object. By default, Claude uses a private
loopback Anthropic Messages relay and the native SDK transport dispatch context.
MCP `_meta.claudecode/toolUseId` links the native frame to that same identity before
the SDK removes metadata from its public handler arguments.
The relay accepts CRLF, LF and CR line endings in SSE streams, skips comments
and blank data, allows omitted `message_start.message.content` and strictly
increasing non-contiguous content block indices while still rejecting pre-populated
content or reopened blocks, and discards a trailing `[DONE]` only after a terminal
`message_stop` or `error` event. Matching native Claude CLI recovery, malformed or
non-object accumulated tool input JSON registers `{}` while forwarding the original
payload so CLI validation errors retire through the `is_error: true` path (and
malformed inputs that the CLI parses as `{}` still match `PreToolUse`), and
mid-stream SSE `error` events drop any open unregistered tool block, mark the
stream stopped, and forward the error without aborting the session. The relay warns once per request for each compatibility or
recovery case: a discarded marker, blank data, accumulated whitespace-only deltas
using the initial tool input, invalid or non-object tool input JSON, or an
upstream stream error. Failures report the decoding or protocol stage and
structural metadata in stderr. Message text, tool input and credentials stay out
of these diagnostics. The relay holds tool input deltas until the block closes.
Named non-JSON constants use the malformed-input fallback. Numeric overflow
registers as a null field, matching the CLI callback. Inputs with a lone UTF-16
surrogate or nesting beyond the service IPC budget receive a per-call error.
They never reach the tool handler or service registration. The next call can
use the same resident client.
Qoder uses completed model tool blocks from the Worker's private partial
output and verifies each Hook against its native control-dispatch context. For
child tools, a private stream-start frame reserves the native ID under an active,
admitted parent Agent. A PreTool or permission callback can arrive before the
complete assistant frame; it waits inside the native cancellation boundary for
that frame and its registration acknowledgement. The callback input cannot supply
missing model parameters. Pending producers count toward the active invocation
budget and have a fixed 12-second deadline, starting when the child's stream-start
frame arrives and ending when its complete assistant input arrives. This bound
is independent of Provider event budgets and currently has no configuration
override. Slow parameter streaming can exceed it and fail the owning Query;
the adapter never authorizes from partial or callback-supplied input. Cancellation,
mismatched identity or parent
completion blocks new authorization; result barriers still drain original callbacks
before retirement. Unknown IDs fail immediately.

Only active details are retained. After result adoption, closing fences new Hook
opens, cancels/joins unfinished Provider work, removes both phase correlations,
and retires the invocation. Claude retains a small adopted-call record until its
native completion Hooks finish and the result enters the next model request, or
until execution drain. Its callback registry includes caller Hooks, permissions
and managed MCP callbacks, including asynchronous `finally` after SDK cancellation.
Cancellation before callback entry reclaims only the pending dispatch ticket;
the invocation keeps its replay guard until retirement. A cancelled ticket cannot
enter later. Once entered, a callback remains pending until its cleanup finishes.
For Pi and Claude, a Result is delivered and the next query admitted only after
drain. A new prompt cannot reuse a still-active execution. Native history remains SDK-owned.
Pi opens one execution per prompt and fences new model production/registration
before drain. Retirement transport errors latch failure and preserve the unacknowledged
identity; bridge-local producer details are cleared even when drain fails.
Delayed model results carry the producing execution generation and cannot enter
a later prompt.
The Claude relay also adopts explicit native `is_error: true` results in the next
model request after their callback dispatches drain. CLI input validation can emit no Hooks, and native
permission rules can emit PreTool without a failure Hook. Only issued or allowed
calls can take this error path; successful results require completed AW PostTool,
and any latched AW callback failure still stops delivery.
Execution drain fences queued registrations, waits for the current registration
and result adoption, then retires acknowledged calls. Incomplete, unissued stream
fragments are discarded; a missing registration acknowledgement prevents reuse.

The service keeps a sequence high-water mark plus the active map. Replayed
registrations, retired/unknown callbacks, changed input, foreign sessions and
closing calls fail closed. Slow earlier calls remain active while later calls
retire. There is no TTL/LRU eviction of active identities or cumulative call quota.
The producer and Adapter are trusted integration code in the owned worker, not a
sandbox against arbitrary code running under the same UID. Service generation,
binding identity, PID/start ticks, UID and PID namespace fence stale handles.

## Entrypoints and native transport

Claude target argv is `[python3, -m, aw_claude, --, -m, application]`, or a script
path after `--`. Foreground Gunicorn can use `-m aw_claude -- -m gunicorn ...`.
Create clients after fork through `aw_claude.create_client(options)` and in-process
MCP servers through `aw_claude.create_sdk_mcp_server`. Preserve native tool closures
and permissions. Use `connect/query/receive_response/interrupt/disconnect` and
close in `finally`. Sequential queries reuse the native process and conversation;
concurrent work uses independent clients. Each query accepts a string or a finite AsyncIterable containing one user message.
A multi-message iterable is rejected before native input: CLI coalescing makes its
terminal count ambiguous. Use sequential queries for successive turns.
SDK `session_store`, mirroring and resume materialization retain SDK ownership:
AW constructs its transport after materialization and disconnects before SDK cleanup.
Closed or inherited clients cannot reconnect. Each transport retains one reader;
once closing starts, it rejects reconnect and new reads before native CLI launch,
even if cleanup fails. Create a new client for a fresh scope and transport.
Options are copied.

The relay binds a random loopback port with a per-client secret path. It forwards
original authentication and model request bytes, projects response tool IDs, and
checks adoption before a tool result enters the next request. It does not log
credentials or model content. Non-loopback upstreams require TLS by default. The selected target can grant
HTTP to exact hosts or host/port pairs in both managed and application-owned resident workers.
See the [configuration reference](../../../../../../docs/developer-guide/en/aw/configuration.md#claude-sdk-model-gateway).
HTTPS uses
system trust plus `SSL_CERT_FILE`/`SSL_CERT_DIR`. HTTP(S) proxies and `NO_PROXY` are
honored, including port-specific `NO_PROXY=host:port` rules and IPv6 hosts.
The CLI connects directly to the relay. AW adds its exact loopback host and port to
the CLI proxy exclusions and checks the effective bypass before submitting a prompt.
The relay uses the original proxy settings for its upstream connection.
Redirects, SOCKS proxies, Bedrock/Vertex/Foundry transports, unsupported
response blocks, corrupt SSE frames and truncated streams fail visibly; no direct
fallback bypasses identity registration. Supported blocks are text, thinking,
redacted_thinking and client tool_use, in JSON or SSE Messages responses.
An unauthenticated connect/close or malformed header is discarded without changing
session state. An authenticated downstream disconnect cancels and joins its
upstream request, allowing native stream interruption followed by another query.
Result delivery waits up to five seconds for authenticated producers to drain;
in-flight service acknowledgements settle before their producer exits. Upstream
connection failures and protocol corruption still latch failure and stop the task.
Relay shutdown closes admission, cancels and joins handlers, then waits for the
listener and HTTP client to close within one five-second budget. A timeout means
native work has not drained. Process ownership determines how AW handles it.

Per-client transport bounds: eight authenticated requests and a separate maximum
of 32 unauthenticated handshakes with a one-second header deadline. A full handshake
pool closes new connections until a slot clears; authenticated request overload
fails closed. Other bounds are 64 KiB headers, 32 MiB request/JSON response,
one MiB SSE frame/tool input, 10-second upstream connect, 30-second body,
60-second upstream read and 600-second total request. These bound active resources;
conversation compaction remains the application's/SDK's responsibility. Model
transport changes need acceptance against the actual production endpoint and TLS
configuration. The SDK transport and `_connect_inner` interfaces are verified with
SDK 0.2.88. The native init frame must report valid CLI version metadata; the
verified CLI baseline is 2.1.161. The relay is validated with HTTPX
0.28.1. Upgrades require rerunning acceptance.

Pi exports `createSession({sdk,cwd,...options})` and
`runWorker({createSession,closeSession,withSession,args})`. Return a fresh public
AgentSession with the admitted cwd and native callbacks installed. The managed
factory adds `close()`; `withSession` closes in `finally`. One session supports
sequential prompts and SDK custom tools, including MCP clients exposed as tools.
AW guards public model/tool callbacks; changing them requires a fresh session.

Legacy Pi/Claude direct task-worker entrypoints retain their original policy and
1,024-correlation boundary. Long-session reclamation is enabled by the explicit
resident factories above. Pi rejects modules exporting both `run` and `runWorker`.

### Ordinary Qoder SDK Queries

The application selects the bridge's `startDaemon`, `createQuery` and
`createSdkMcpServer` factories. `createQuery` opens and acknowledges a child scope
with the canonical cwd and captured environment, then uses the shared scope
transport to register, invoke and finish sequenced calls. Original application
Hooks keep native IDs; AW callbacks receive the registered UUID. Native partial
messages stay private unless `includePartialMessages: true` was requested.
See the [worker guide](../../../../../../docs/developer-guide/en/aw/agents/qoder-sdk.md)
for startup and supported options.

Each Query returns a frozen public facade. The native command-queue barrier and
original callback finalizers must finish before a completed tool is retired.
Early return, cancellation and transport loss join native close, Hook, permission,
credential, model, memory/evolution gate/result and MCP callbacks, plus in-flight
`sendHostAction()` fallback cleanup, before releasing the scope. Cleanup failures
retain ownership until worker exit. Daemon stop closes its Queries and joins
active credential callbacks, including callbacks installed by runtime
`daemon.auth(payload)` and callbacks still active from earlier credentials.
The daemon keeps its captured environment; each Query rejects `env` and `auth`
overrides. Use separate daemons or direct Queries for distinct credentials.

Managed MCP uses a fresh server per Query, retains native schemas and result
envelopes, and rejects schema changes to approved arguments before handler entry.
Matching native MCP Hooks delegate policy execution to the managed control
request, so each phase runs once. The child invocation binds the exact
server/tool/arguments and Query; the pinned protocol supplies no parent model
tool ID for that control request.

Qoder admits `tool.before` observe/block and `tool.after` observation. Ordinary
resident Queries support after `on_error: withhold_result`: a required failure
fences the Query and closes native transport before the callback responds. This
prevents unverified result delivery and later dispatch; completed tool side
effects remain. `report` preserves the original native result. Result replacement
remains unsupported. Explicit managed handlers can acquire per-tool credentials
through `awExecutionFactory`; see [private execution leases](private-execution.md).
Native close, lease drain and original callback cleanup share a 60-second deadline.
A failed tool with confirmed credential revocation still releases its scope;
uncertain lease cleanup retains ownership and fences the worker. Ordinary Queries
start configured bounded observation after scope acknowledgement; close drains
reads and releases source claims. Qoder SDK callback facts retain unverified
source identity and unknown coverage. Active task snapshots remain immutable;
idle root updates apply to the next Query.
The separate [reloadable Qoder SDK path](../runtime/policy-reload.md#qoder-sdk-request-admission)
retains its 1,024-correlation boundary and request/feature limits.

## Capacity, failure and deployment

`spec.daemon.limits` sets **concurrent** budgets. Defaults are 64 bindings
(including host bindings), 128 live events, 64 Provider calls, 128 connections and
256 active invocations per binding; each field accepts 1..4096. A binding includes
preparing, admitted/idle and draining clients. Each binding has at most 64 configured
steps across its events. The connection count includes control RPCs as well as
ordinary work. Sixteen additional connections admit only status, stop, close and
release operations once the shared limit is reached. Overload rejects admission without bypass, hidden retries or
new budgets. After existing work drains, new identities can use reclaimed capacity.
A rejected registration consumes its sequence, so retrying it cannot reopen work.

`aw service status --config aw.yaml` exposes limits, current bindings/invocations/
correlations/calls/connections, peak active invocations per binding, rejection
count and reason counters. Memory for AW correlation grows with active work;
audit disk and SDK conversation history require separate retention. Limits need
production concurrency measurements; increasing them does not add lifetime turns.

Claude resident `tool.after` report steps recover from completed Provider nonzero
exits, incomplete input, Provider error replies, protocol errors and verified
executor deadlines. The service retains the coarse `failure: transport` category
and adds `failure_detail` (`deadline_exceeded`, `cancelled`, `cleanup`, or `other`)
to its terminal audit and response. Response adoption permits only the deadline
subtype of transport faults; unknown or missing details remain failures. A neutral
reply retains the original result for native HTTP MCP and built-in tools, then the
resident callback acknowledges invocation completion before model delivery. The
same drained client accepts the next task.

When a pre-tool check cannot confirm admission but the scope and invocation ownership are still
valid, the resident denies that call before the tool runs. An invalid managed MCP handler result
becomes a tool error before `tool.after`, so the Hook and model receive the same error status.
The client can continue in the same conversation after either outcome. Loss of trusted scope or
invocation ownership, malformed native result directives, and cancellation or cleanup that leaves
callbacks undrained interrupt the execution.
Pi retains its existing audited after-report recovery.

Normal policy denial and Tokenless retry suggestions remain native denials;
fresh retries traverse native permissions and PreTool again. Unsupported compression
classified successfully preserves the result. Security denial keeps precedence.

Pi blocks callbacks and model requests before it awaits native abort during
close or `session.abort()`. Explicit abort invalidates the session. Close retires
it even if native abort or disposal fails or the 12-second drain deadline expires.
The caller receives the native error. The same worker can accept a new
`createSession` call. After a successful prompt, the session remains usable.

Claude allows five seconds each for interrupt acknowledgement and callback drain.
During teardown, a failed interrupt still permits SDK disconnect (up to 12 seconds),
relay shutdown and callback drain. AW retires the client in all cases.

- The `aw run` launcher owns the foreground group. If native work cannot
  drain or an active interrupt fails before teardown, AW terminates that
  group. A supervisor must restart the group and its SDK children.
- The application owns the host group with `prepare_native()` and
  `ResidentClaude`. AW reports failures to the caller and withholds an
  unconfirmed `ResultMessage`. Only the affected client must disconnect.
  AW leaves the host group and sibling clients running.

After native work drains, both adapters log unconfirmed session-end or Scope
cleanup to stderr and preserve the native result or error. Scope release has a
six-second transport limit. For managed policy updates, the adapters retain the
reservation until native work drains and Scope cleanup succeeds.

A scope must acknowledge handoff within five seconds. Closing an already reclaimed
ACK-expired scope succeeds; stale identity and transport failures still fail. Worker/launcher death,
parent release and lost handoff reclaim descendants. The service rechecks owner
identity after durable started audit and immediately before Provider invocation.
Failed audit, release or cancellation cannot revive a closing invocation.
An alive idle client has no inferred business deadline: the application must
close it and bound request admission. Remote side effects need tool cancellation.

Both ordinary and restricted `--reloadable` Qoder SDK launch forward external
termination to the unreaped worker PID, preserving native daemon and callback transports for worker-owned cleanup.
Other launch modes forward to the owned group. Internal failure still signals the
whole group; worker exit and deadline expiry always reclaim that group. Kernel
terminal signals follow the foreground group independently of launcher forwarding.
The launcher starts forced cleanup after the target's `shutdown_grace_ms` grace period, defaulting to two seconds.
Timing starts when the foreground loop first forwards an external termination
signal; repeated signals do not reset it. Pre-forwarding waits and final process
cleanup are outside this interval. Internal readiness/lifecycle failures retain
a two-second grace before forced cleanup. Cleanup of a naturally exited Agent's
remaining children starts immediately. Drain HTTP admission and finish/close
requests **before** sending termination when graceful completion is required.
Coordinate Gunicorn graceful-timeout and AW's outer grace period; neither performs
application draining or guarantees SDK cleanup. Deployment acceptance must test
draining, forced shutdown, worker replacement and supervisor restart in the actual image.
Already executed local or remote tool effects cannot be undone by PostTool.

Active scopes retain their admitted policy snapshot; root updates require idle
admission and affect subsequent scopes. Upgrade/rollback CLI and daemon together:
drain, stop the old daemon,
install the matching build and restart. Wire v1alpha7 rejects older live bindings;
configuration v1alpha1 and Provider v1alpha1 stay unchanged.

Acknowledged resident scopes own their configured observation worker. Pi and
Claude retain metadata from configured Hook callbacks with unverified source
identity and unknown coverage; empty policies add no observation callbacks.
`evidence.mode: off` disables collection. Both Claude message consumers drain
callbacks before ResultMessage and reject EOF without that terminal message.
Claude owns and explicitly closes its response and transport iterators during
teardown. Dispatch identity is restored only in the reader task that installed
it. The SDK transport receives cancellation before native process cleanup,
so its GeneratorExit handler cannot defer closure to process exit. Unexpected
reader and native cleanup failures remain visible within the cleanup deadline.
Claude tests cover both consumers, fresh clients after repeated Hook failures,
and CLI exit after EOF even when the interrupt fails during disconnect.
Pi tests cancel a running tool. After a close timeout, they verify that the old
session rejects model requests and a fresh session on the same worker completes
a protected prompt while the old tool is still paused.

Task cwd/environment come from trusted integration factories and also configure
Provider execution. Do not forward tenant-controlled loader variables or executable
search paths into that environment; tenant isolation needs a separate contract.

## Acceptance and full Tokenless dependencies

Daily matrix cases cover 10,000 retired registrations with a slow active call,
changed input/replay, resource overload/recovery, service Provider execution,
configuration bounds, callback drain, owner death and audit failure. Pi and Claude
also cover atomic protocol selection and late close during retirement. Claude
native acceptance covers partial text/tool stream interruption and client reuse,
input-validation and permission-rule errors, plus numeric Hook/MCP round trips.
Pi native barriers cover public abort before/after tool execution, waiting for
retirement acknowledgement, and rejecting prompt/model/registration reuse after
retirement rejection or transport timeout. Pi and Claude verify reuse after ACK
expiry. Their native tests use pinned real SDKs and Tokenless: each retains one session for 1,280 calls over
five executions, with 768 calls in one execution. Claude mixes 640 Bash and 640
managed MCP calls and verifies compressed text in the next request. Reports include
RSS, FD/thread counts, elapsed time, active state and final zero bindings/events.
Cancellation barriers verify delayed custom-Hook cleanup, rejection of a new query,
subsequent reuse, and termination of the `aw run` group when native callbacks
never drain.
These fixtures measure regression behavior; production load targets need actual
SYSOM traffic, image dependencies and endpoints.

Qoder's pinned parser suite covers identity and callback drain, 1,280 completed
calls, transport loss, managed MCP schemas/envelopes and Hook delegation, unmanaged
MCP contexts, memory/evolution gate/result callbacks, `sendHostAction` fallback
cleanup and native invalid-option rejection. Ordinary resident Queries admit strict
Post policies; hosted-Worker acceptance verifies failure, timeout, withheld output
and stopped subsequent dispatch. Private-lease fixtures verify isolation, redaction,
late acquisition cleanup and worker fencing. The
[native inventory](../../../../tests/native-matrix.json) records daemon and
hosted-Worker acceptance separately from parser checks.

| Delivery | Boundary / remaining work |
| --- | --- |
| Owned scopes and resident factories (#8953/#8954) | Per-client context, owner death, bounded release, common startup |
| Managed MCP (#8955) | Explicit handler source, native permissions, successful single-text adoption |
| Long sessions (#8956) | Producer identity, callback drain, state reclamation, concurrent budgets |
| Qoder resident adoption (#9069) | Ordinary Queries support strict Post and per-handler private leases with Hook-visible redaction. MCP parent tool correlation and Post replacement remain pending; idle root updates use immutable Query snapshots, and configured Hook facts retain unverified source identity. |
| Schema / BeforeModel (#8952) | Admit a request event/effect; classify actual tools/context after resume/compaction; preserve routing and cache/signature semantics; prove model-visible adoption. The relay supplies a request location, not these contracts. |
| Retrieve (#8952) | Register recovery before lossy output; authenticate markers; tenant/task storage, TTL/quota, byte-exact retrieval, no recompression. |

The shared Tokenless Provider currently executes PreTool/PostTool. Its backend
Schema/Retrieve operations need the remaining contracts above. Generic MCP shell
security and remote RTK need declared semantics and execution-location evidence;
opaque names/arguments cannot establish a shell contract.
