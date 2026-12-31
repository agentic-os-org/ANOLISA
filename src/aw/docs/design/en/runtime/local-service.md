# Local service and client

[中文版](../../zh/runtime/local-service.md)

[Design index](../README.md) · [Architecture](../architecture.md)

`aw-service` exposes prepared Provider execution through a standalone Linux
process and a reusable synchronous Rust client. One service owns one immutable
AW configuration snapshot, its live bindings and events, and durable execution
metadata. The `aw run` client starts a configured Agent with session-owned native
Hook entries; the daemon is independent of that foreground Agent. Service
execution records do not certify that an Agent adopted a response.

## Component ownership

| Component | Responsibility |
| --- | --- |
| `aw-service::Server` | Private endpoint, configuration identity, binding/event lifetime, bounded RPC handling and audit storage |
| `aw-service::Client` | Versioned requests with one caller deadline and no automatic retries |
| `aw-host` | Provider discovery, configuration validation, admission and once-only step invocation |
| `aw-exec` | Child-process deadlines, output limits, cancellation and process-group cleanup |
| `aw-core::journal::FileJournal` | Durable reservations and verified metadata record chains |
| Native Adapters | Check entrypoint versions, normalize callbacks, retain native scheduling and apply supported effects; see [Adapter dispatch](../adapters/adapter-dispatch.md) |
| `launch_service` | Resolve private paths, verify an existing configuration revision or start an on-demand service |

The service reuses `FileJournal` as storage. It does not run Core plans or produce
Core execution/adoption receipts. Provider-private settings remain in
`spec.providers.<name>.config`; no security-engine rules are embedded in the
service.


The accept loop polls owner pidfds alongside the two sockets. Its wait is bounded by
pending confirmation and bridge-validity deadlines and the existing 5 ms
external-cancellation interval. Owner checks retain a procfs directory descriptor
and verify live UID and PID namespace; the pidfd pins process lifetime without
reopening and parsing `/proc/<pid>/stat` on every check. Opening a watch revalidates
the original identity. If pidfd setup is unavailable, checks use the existing
procfs path. Cancelled owners leave the poll set while preparation and cleanup
drain, preventing repeated wakeups from an already-readable exit descriptor.
Registration replay records retain only process identity. Active preparation,
owners and in-flight polls hold watch descriptors; cleanup closes them after
the last holder finishes, while replay fences remain for the daemon generation.

## Endpoints

One daemon publishes two Unix sockets under its private state directory.
`aw.sock` accepts administrative operations such as binding, policy updates,
service stop, audit inspection and CLI attachment intents. `io.sock` accepts
protocol discovery, owner-verified SDK registration and acknowledgement,
task scopes and semantic callbacks. It rejects administrative requests with
`management_endpoint_required` at the listener boundary. Status on `io.sock`
advertises protocol versions. Runtime inventories and audit stay on `aw.sock`.

Keep `aw.sock` and the service state directory in the management environment.
`aw.sock` is a fully trusted management capability; same-UID processes with
access to the state directory share that trust. The sockets enforce different
trust levels only when deployment exposes `io.sock` without `aw.sock`, for
example through a separate application filesystem namespace. The service checks
same-UID Unix peer credentials and pins the peer's process generation. SDK
callbacks and task RPCs use the exact owner process. Native Hook transports and
native factory readiness/release use the recorded process ancestry. SDK
registration selects an admitted configuration snapshot. On `io.sock`, any
supplied configuration bytes must match the daemon's startup snapshot.
`aw-service/v1alpha7` framing and SDK operation shapes are preserved.
After an unclean shutdown, restart in the same private state directory to reopen the journal.

## Local protocol

[wire.rs](../../../../crates/aw-service/src/wire.rs) defines the experimental
`aw-service/v1alpha7` protocol. Version 6 daemons lack producer registration and
retirement, so discovery rejects them before binding. Version 5 task-scope daemons lack the native-request
idle check for `unbind` and are rejected during discovery. It is separate from the Provider stdio protocol
`aw-provider/v1alpha2`. Each connection carries one length-framed JSON request
and one response. Each frame can contain up to 9 MiB. The decoder accepts up to
40 levels of nesting and 1,638,402 JSON values per frame. Each scalar, array and
object counts once, including the root. The frame budget covers three parts.

- A 1 MiB native input uses 1,048,577 values, one per byte plus the array itself.
- The normalized event has a separate 1 MiB limit. Each additional value needs
  at least two bytes on average, including JSON syntax. The budget allows
  1,048,576 / 2 + 1 = 524,289 values for the event.
- The budget includes 65,536 more values for the RPC envelope, environment and
  diagnostics.

A request contains `api_version`, `identity`, `deadline_ns` and `operation`.
`Client::connect_with_status` returns the authenticated discovery status with
the retained client. Service adoption checks the revision, PID and audit health
from that response without issuing another Status RPC. It is a snapshot at
discovery time; subsequent calls still validate the retained identity.

The initial `status` request may omit identity. Every subsequent request must
match the service's fresh generation and the SHA-256 revision of its original
configuration bytes. Restarting the service invalidates existing clients and
handles, even when the file is unchanged. Editing the file does not reload a
running service.

`Client::connect` discovers an unknown service identity. Callback transports
with an already-issued binding use `Client::from_identity` to retain that
identity without an extra Status exchange. Construction performs no I/O;
every operation still checks the Unix peer, protocol, generation, configuration
and deadline. A stale binding fails without rediscovery or automatic retry.

The shared JavaScript and Python Scope transports acknowledge the installed
native routes, enable invocations and obtain the watch revision through one
`aw scope --action activate` child. The service operations retain their order
and share the CLI's five-second deadline. The native owner checks its seams
before and after activation and closes the child scope on failure, including
a lost response after acknowledgement. The individual scope actions remain
available to existing callers.

| `operation.method` | Input beyond the envelope | Result |
| --- | --- | --- |
| `status` | None | PID, `semantic_endpoint`, resource counts, audit health and unverified adoption status |
| `bind` | `target`, trusted `capabilities`, absolute `cwd`, complete `environment` | Service-issued `instance_id`, identity and preparation `audit_key` |
| `own_instance` | `instance_id`, launcher `pid` | Immutable process ownership and an audit key |
| `open_scope` | root `parent_id`, launcher or descendant worker `pid`, absolute `cwd`, complete `environment` | Independently prepared task binding under the root policy |
| `acknowledge_scope` | task `instance_id` | Enable callbacks after the owner receives its handle, within five seconds of preparation |
| `unbind` | `instance_id` | Release after events close; reloadable instances also require complete native request/tool idle |
| `release_instance` | `instance_id` | Cancel and drain this instance, then release its binding without stopping the shared service |
| `open_event` | `instance_id`, normalized `event`, optional `result_status` for tool.after | Event ID, instance ID and admitted step IDs |
| `enable_submissions` | `instance_id`, before any input claim | Enable monotonic input turns and reclaim details after closure |
| `close_input_event` | `instance_id`, `session_id`, `turn_id` | Cancel and drain a submission; retire details for sequenced bindings |
| `open_hook_event` | `instance_id`, normalized `event`, exact `native_input` bytes | Shared native event handle; repeated callbacks retain the original deadline |
| `close_hook_event` | `instance_id`, event name `event`, `session_id`, normalized `call_id` | `{"closed": true}` after cancelling the correlation and draining its active event; later opens are fenced |
| `invoke_step` | `event_id`, `instance_id`, `step_id`, optional `native_environment` | Structured candidate effects, explicit native bytes/status, or execution failure with call metadata |
| `close_event` | `event_id`, `instance_id` | Cancel unfinished work, join children and acknowledge closure |
| `start_observation` | `instance_id` | Start one optional instance observer; bounded source compatibility probe |
| `observe_hook_event` | `instance_id`, normalized `event`, original `native_input` | Corroborate a pure callback and queue bounded evidence; no action dispatch |
| `report_run` | `instance_id`, typed `outcome` | Record actual launcher-reported started/exited/failed state |
| `freeze_context` | `event_id`, `instance_id`, original `candidate_revision` | One immutable bounded evidence context; no step invocation |
| `audit` | Preparation or event `key` | Verified durable envelopes and a `terminal` flag |
| `stop` | None | Acknowledge requested shutdown; process exit completes cleanup |

For manual tool completion, `open_event` accepts a typed operation-level
`result_status` or the existing `event.tool.result_projection.status`. The
service compares the reported status with any recognized native completion
callback outcome and persists the ExecutionEvent before acknowledging the open.
The operation field requires valid public metadata. A projection-only request
with missing public metadata keeps its Provider path and records an audit gap.
See the
[completion input and runnable audit example](../../../../../../docs/developer-guide/en/aw/reference/cli.md#manual-rpc-completion-audit).

Event handles include the original `candidate_revision`. The explicit
`freeze_context` operation uses only configured sources and corroborated native
identity, retains the original deadline, and journals metadata only. See
[Trusted evidence and bounded context](evidence-context.md). Upgrade clients,
callback binaries and the owned daemon together for v1alpha3.


`bind` invokes real `describe` and `validate_config` exchanges for structured
Providers; explicit native commands have no such handshake. Capability evidence
comes from the trusted same-user caller, never from Provider claims. Preparation
pins the working directory, explicit environment and configured commands for the
binding. The Qoder launcher also pins `QODER_PROJECT_DIR` and
`CLAUDE_PROJECT_DIR` to that verified directory for command compatibility; it
also reproduces Qoder's source/version/site metadata from the launch snapshot. It
does not copy arbitrary callback environment or per-Hook `env` into Provider
context. Later requests cannot change that context. A preparation failure may return an
`audit_key` without a successful binding; the Rust client exposes it through
`Error::Attempt`.

The environment stays a JSON string map when all entries are UTF-8. Otherwise it
is an array of `[key_bytes, value_bytes]` pairs, each encoded as byte arrays. This
preserves Linux environment bytes through Agent, native Hook and Provider
execution. Empty/duplicate keys, NUL bytes and `=` in keys are rejected.

During binding preparation, connection closure, service shutdown or expiry cancels
the Provider work and releases its slot after cleanup. A failed binding response
write also releases the created instance. `aw run` observes termination while
waiting for this reply; the reusable client exposes `call_cancellable` for callers
with their own cancellation flag. Preparation side effects are not rolled back.

Binding, task-scope and policy preparation wake the connection monitor when the
worker finishes, including failure. A private socket pair carries completion;
the same poll observes peer disconnects and retains the bounded shutdown and
deadline checks. Completed work does not wait for the next cancellation poll.

For raw native commands, `invoke_step.native_environment` can carry the complete
callback environment using the same byte-preserving encoding. It replaces, rather
than merges with, the bound environment;
an omitted value retains the bound environment. Structured Providers ignore it.
The snapshot permits at most 4096 entries and 1 MiB, rejects invalid keys and NUL,
and never enters event input, correlation digests or audit. An invalid snapshot
consumes the step claim and produces a visible execution failure without extending
the event deadline. It is an RPC field, not a new `aw.yaml` option.

The current service admits structured `input.submit` and `tool.before` with `observe`/`block`,
`tool.after` with `observe`, and explicit native steps at those tool points. It
rejects enabled unsupported events, structured `ask`, input replacement,
final guards and stronger execution guarantees. A successful empty effect list
adds no restriction and grants no native permission. A successful policy block
is distinct from a failed invocation whose `failure_action` is `block`.

Protocol v1alpha2 rejects v1alpha1 daemons during status discovery, before any
binding or callback. Stop old sessions and their daemons using the old binary
before upgrading the CLI and daemon together; never replace a live socket.
This separates the callback-environment wire change from the unchanged
configuration and Provider protocols.

## Resident hosts and task scopes

`own_instance` pins the same-user launcher's PID, start ticks and PID namespace.
`open_scope` inherits the root's admitted target, capabilities and configuration,
then runs Provider preparation with the task's own cwd and complete environment.
Nested scopes and restricted reloadable roots are rejected. Existing root observation
retains run metadata while each acknowledged task owns independent observation.
Ordinary resident Qoder SDK/QwenPaw roots may enable idle policy updates; their
whole-task reservations and immutable child snapshots follow
[the policy update contract](policy-reload.md#ordinary-resident-task-snapshots). The owning
worker must be the launcher itself or its descendant; forked workers create new
scopes after fork. Process identity corroborates lifetime within the same-user trust boundary.

A new task stays closed to callbacks until `acknowledge_scope`. The owner must
retain the returned handle in its cleanup guard before acknowledging within five
seconds. Lost responses expire even when the worker remains alive. Expired or
repeated acknowledgements fail; no callback can extend this handoff window.
Acknowledgement commits under the admission lock within that window, before its
success audit record is written. Callbacks remain locked until durable completion;
slow audit I/O cannot turn a committed acknowledgement into a deadline rejection.
An audit failure cancels the task, rejects callbacks and leaves reclamation to maintenance.

Every task owns its events, replay fences and Provider context. Release cancels
all sibling work before draining it, also cancels pending scope preparation, and
serializes concurrent closes. A closing root admits no new scopes. Connection
loss cancels preparation; an undeliverable successful response releases its slot.
Maintenance reaps dead launcher/worker scopes and checks start time to reject PID
reuse. Queued steps recheck both owners after ordered predecessors and again after
durable audit, immediately before Provider invocation. If the wait for cleanup
times out, the binding stays in `draining`. Maintenance retries bounded work.

An approval notification holds an instance reference through the final audit attempt.
An executor cleanup error fences its owner and records an unconfirmed result on that reference.
Once the last worker drops its reference, release checks the result before removing the binding.
An unconfirmed result blocks release of the instance and its parent with `instance_cleanup_unconfirmed`.
Maintenance stops retrying those bindings for this Service generation and continues with other owners.
The Service cannot safely reuse the PID or repeat the notification. A restart frees the slots and requires new registrations.
It does not verify cleanup of the old process group.

Concurrent budgets live in `spec.daemon.limits`: bindings 64 (including roots),
event slots 128, Provider calls 64, connections 128 and active invocations per
binding 256 by default. Each field accepts 1..4096; status exposes usage, peaks and
rejection reasons. Preparing, idle and draining bindings count toward capacity.
An event that expires before a step is claimed retains only that step's failure
reply and original policy action. Its worker and event payload are released;
no extra Host reference is kept.
Live events and retained expiry handles share the event-slot limit; status exposes
`resources.usage.event_slots` and `resources.usage.expired_events`. Each step
can consume its retained reply once. Explicit `close_event` or unbind reclaims
the handle; native events also reclaim it after all retained replies are consumed
or their native correlation is closed. The terminal audit records `expired` and
the retained steps' failure actions. Expired handles do not count as active work
for idle policy updates. Closed or unknown handles still return `unknown_event`.
Resident Pi/Claude and ordinary Qoder SDK producers register strictly increasing
invocation sequences. Each ordinary Qoder Query owns one acknowledged child scope;
its native queue and original callbacks drain before invocation retirement and scope release.
Protocol enable and legacy event admission share one lock. A binding that has
admitted legacy work cannot switch protocols after that work completes.
FinishInvocation fences new opens, drains workers and retires both phase claims;
final identity and correlation removal is atomic against late close requests.
Unknown/retired callbacks fail closed while the sequence high-water mark rejects
old registrations. Slow active calls remain retained. These bindings have no
cumulative correlation quota. Legacy bindings retain their 1,024-claim boundary.
See [long sessions](../adapters/resident-sdk.md) for model identity and callback drain.
[Audit retention](#audit-retention) is independent of SDK conversation history.
Disk or audit failures stop admission. Service generation and owner checks remain mandatory.

Upgrade CLI and daemon together to `aw-service/v1alpha7` after draining old
sessions and stopping the old daemon. The configuration and Provider protocols
retain their versions. Rollback requires the same drain/stop procedure.

### Continuous bridge validity

Shared JS/Python consumers start `watch_scope` after task acknowledgement and
invocation admission. `check_scope` binds the original worker PID and immutable
policy revision to the existing task owner; the outer binding pins service and
task generations. Covered registrations and Hook dispatch recheck validity.
Qoder verifies installed producer, control-dispatch and transport functions;
QwenPaw verifies its existing middleware, parser and Toolkit dispatch seams.

Idle checks run two seconds after the previous check completes, with a six-second
CLI timeout. The service rejects a scope after fifteen seconds without a
successful check, even if its worker remains alive. Explicit probe failure or a
revision mismatch permanently fences that scope. Reconnecting cannot revive it.
These checks preserve the declared coverage boundary: native capabilities outside
AW coverage retain their original authorization behavior.

Failure cancels active Provider work while retaining the live task's ownership
until native callbacks, work and credentials finish cleanup. Invocation retirement
remains available; independent sibling scopes retain their own validity.
Concurrent closes join one cleanup. A late open response is closed without
acknowledgement. Recovery requires a fresh scope after cleanup and never replays
side-effecting calls.

`status.instances[].scope_validity` separates `native_alive` from `covered_bridge`
(`pending`, `ready`, `failed`, `unavailable`, `unmonitored`).
`inspect.service.resident_scopes` summarizes task counts; older-service data is
`null`. Startup `ready` cannot establish continuing validity. New consumers reject
services without watch operations at task admission; drain existing tasks and
upgrade CLI, adapters and service together.

## Shared event lifetime

An Adapter opens an event once, then sends individual `invoke_step` requests in
the order and concurrency required by its native framework. Client clones can
invoke different steps concurrently. The service does not rerun failed steps. Qoder after events with a final
replacement order their AW invocations inside the service; all other scheduling
follows the Adapter and native framework. Each step may be attempted once in that event.

The Adapter must share the returned handle across callbacks belonging to the
same native event. A native session or tool-call ID is correlation data, not
proof that two callbacks belong to one service event. `open_hook_event` correlates
nonempty session/tool-call IDs and event name inside a prepared instance, then
requires the same normalized event and exact native bytes for subsequent opens.
When Hermes has a final after replacement, completion observation and the native
transform seam share a comparison that normalizes only `hook_event_name` and the
observer-only `extra.middleware_trace`. Tool inputs, results and all other fields
remain bound; the first callback's exact bytes are still forwarded to native
commands. The two seams reuse the same budget and once-only step claims.
OpenClaw after identities use the pinned native case/alias policy names; before
inputs and raw native names remain unchanged. Compression precedes native
completion observation. Its private
callback frame binds both phases to the exact original middleware snapshot;
completion metadata and the native sanitized result form a separate observation
view. The first completion view is pinned, so later metadata changes are rejected.
Host view changes cannot alter identity/input, renew the deadline or reset claims.
Private correlation fields are removed before Providers or native commands receive
input. Native commands receive the exact serialized completion payload. Other
Adapters continue requiring their original immutable bytes.

It retains closed and failed-open claims until instance release; they cannot
create a new budget. Opening an independent event per step is not valid shared
event scheduling. The current per-instance correlation limit is 1,024 events.

Submission events correlate `(input.submit, session_id, turn_id)` within the
prepared instance, independently of the tool invocation ledger. They carry
`input.text` and no `tool` object. Repeated step callbacks retain the first input,
native bytes and deadline; changed text or identities are rejected. Completed,
closed and failed-open submission claims remain until instance release, with
an explicit 1,024-claim bound. Ordinary QwenPaw scopes end with each reply;
Qoder releases its scope when the Query closes.

Resident Claude SDK and Pi explicitly call `enable_submissions` before the first
input claim. This selects a separate input high-water mark; tool invocation
sequences remain independent. `turn_id` is then a canonical decimal sequence
starting at `1`, increasing by one for each submitted input across all sessions
in the binding. The producer allocates it only after local projection/encoding
validation and always acknowledges `close_input_event`, including denial,
Provider failure and cancellation. Closing cancels and drains the event before
removing its lease and active identity. Only the high-water mark remains.

Up to 1,024 inputs may be active concurrently; completed inputs do not consume a
lifetime quota. Different active turns may close out of order. Multiple steps
reuse the original turn, session, bytes and deadline. A close arriving before
its open claims the next sequence and fences late callbacks. A retired sequence,
a changed session, a skipped sequence and switching from legacy input claims
are rejected. Capacity failures consume their sequence without admitting an
event. Existing UUID-based consumers, including foreground Claude SDK, keep the
legacy limit until adopting this explicit protocol. New input Adapters can use
the same service operations without introducing a tool registration or new scope.

`close_input_event` takes `instance_id`, `session_id` and `turn_id` and uses the
same cancellation/drain path as tool events. It can cancel before the open wins
and forbids reopening that turn. Instance release cancels pending submissions
and waits for their Provider processes to exit. Metadata audit records the
session/turn and decision, without user text.

`close_hook_event` identifies a correlation by the owning `instance_id`,
`event` (`tool.before` or `tool.after`), nonempty `session_id` and nonempty
`call_id` (the normalized `tool.call_id`; AgentScope uses its invocation ID).
It needs no event handle or input snapshot. It serializes with opens under the
instance's lease lock, records a cancelled claim even before an event opens, and
rejects later opens of that correlation with `native_event_closed`. Repeated
closes are idempotent. If an event exists, it cancels active Provider work and
waits for cleanup and registry removal before returning `{"closed": true}`.
It never creates an event, invokes a step or renews a budget. Cancelled claims
count toward the same correlation limit and remain until instance release.
Cleanup is bounded by the caller's RPC deadline; failure to drain in time returns
`event_close_timeout`, retaining the cancelled claim so the event cannot reopen.

The Qoder Adapter registers one callback per AW step in a shared matcher group.
Qoder retains its native parallel or explicitly configured sequential policy.
An after replacement does not force the native sequential flag, which would also
serialize external Hooks. AW callbacks may arrive concurrently; their admitted
after steps wait for preceding AW attempts, including reported failures, within
the original event deadline. Every callback retains its own native output/status.
Incomplete events expire even if Qoder never invokes the remaining callbacks.
Current native input is immutable: a sequential command that returns
`updatedInput` can change the next callback stdin, which is rejected as a
correlation mismatch and handled by that step's `on_error`. Supporting rewrite
chains requires a separate contract for per-step input snapshots under the same
deadline; raw output forwarding does not establish that support or portable
approval.

The Linux `CLOCK_MONOTONIC` deadline includes connection setup and framing.
A call may have at most 60 seconds remaining. The initial request read sheds a
connection only after one second without received progress, never for slowness
alone; an active sender of a legal frame may take until the sixty-second cap.
`open_event` fixes the event deadline
as the earlier of its request deadline and the configured event budget; subsequent
step calls cannot extend it. If an `invoke_step` RPC has a shorter deadline,
expiry of the response wait cancels the whole shared event; executor cleanup
then reaps owned processes. Closing an event cancels unfinished work, joins its
Provider children and writes its terminal record before acknowledging closure.
Expiry also closes abandoned events. The caller must collect required step
results before native tool dispatch.

Each event worker owns its Host reference and cancellation state, then borrows
one `aw_host::Event` on its stack. Bounded channels route requests into scoped
workers. The shared deadline and claims remain in that one Event; no borrowed
Event is stored beside its owning Host in a self-referential registry.

Concurrent limits are configurable through `spec.daemon.limits`; defaults and
usage are documented above. Each binding permits at most 64 configured steps across its events.
All live connections, including control RPCs, consume the shared connection limit.
The service allows 16 extra workers for control and cleanup. The `io.sock`
listener can use up to 8 of them, including workers that are still reading the
first frame. This lets semantic clients check status and close events when
ordinary requests reach the limit. Even if slow semantic clients use all these
slots, at least 8 workers remain exclusive to `aw.sock`. After decoding, the
service admits only control and cleanup operations above the shared limit.
Overload fails visibly without retries or new execution budgets.

## Audit and uncertain outcomes

A durable reservation precedes Provider preparation or event execution. Each
step has a start record before invocation and a completion record before the
service returns its effects. Audit write failure prevents a successful effect
response and stops further service processing.

Records contain configuration/generation identity, binding and instance IDs,
selected native correlation fields, step/Provider/request IDs, durations, byte
counts and execution status. They omit tool input/results, private configuration
and raw stdout/stderr. Provider diagnostics and effect reason text are not copied
into the journal.

The preparation key comes from `bind`, including `Error::Attempt` on a recorded
failure. An event ID is also its audit key. `audit` verifies the stored chain and
bounds each queried file to 1 MiB. `terminal: false` means no terminal record is
present: the event may still be active or may have been interrupted. It is not
by itself a crash diagnosis. A closed event does not prove that the native Agent
adopted its effects or executed a tool.

Transport loss or an expired client deadline can leave the caller without a
known result. Do not retry the step or infer permission from that uncertainty.
Inspect its audit record. A newly started service can read old-generation
records, but cannot resume their events, recover their handles or replay them.
Journal digests detect corruption; they are not protection against the same
user rewriting the storage.

### Audit retention

`aw-service` keeps one queue for the last 4,096 released ordinary and observation
chains. Under the journal lock, each release adds an eligible chain to the queue.
The service deletes the oldest excess chains and their shadow records.
Active chains stay outside the queue. Lifecycle claims bypass the queue because
their files serve as receipts for duplicate detection.

Release times are not stored. On restart, the service rebuilds the queue from
verified, closed ordinary and observation chains and applies the same limit.
It sorts by file modification time and uses the chain key to break ties.
Recovery skips lifecycle receipts, incomplete chains and records it cannot
identify or verify. See [incremental audit reads](audit-export.md) for the effect on cursors.

## Endpoint, shutdown and restart

The foreground CLI accepts an absolute `--state-dir`. Its existing parent must
be owned by the current user and not writable by its group or others. The service creates the state directory with mode
0700 or requires that mode on an existing directory; it rejects symlinks at these
boundaries rather than changing permissions. The socket is `aw.sock` with mode
0600. An exclusive `service.lock` and same-UID Unix peer credentials protect
service ownership and local access. This is a trusted same-user boundary, not a
sandbox or isolation from other processes of that user.

Explicit `spec.daemon.state_dir` and `spec.daemon.endpoint` values must match the
selected directory and socket. `auto` leaves path selection to the launcher;
`aw service serve` still requires `--state-dir`. `aw run` implements on-demand startup;
`external` requires an existing service. With both paths set to `auto`, the
launcher chooses `$XDG_RUNTIME_DIR/aw/<revision-prefix>` or
`/tmp/aw-UID/<revision-prefix>` when the runtime variable is unset. An explicitly
supplied runtime directory must already be private and owned by the current user.
The path uses a shortened revision to fit a Unix socket; reuse still verifies
the entire configuration revision.

The service validates its startup document once and passes that immutable
configuration to resource-limit and evidence-source initialization. Evidence
validation and public audit projection share the same process-wide compiled
contract registry. New bindings and policy updates retain their own document
validation and Provider admission; no readiness or policy result is cached.

When creating or refreshing a connection record, the CLI waits for the
configuration path lock within the caller's deadline. It holds the lock from
reading the record through startup and publication of the new identity.
A direct restart or a detached child can temporarily remove `aw.sock` while
holding `service.lock`. Before switching to another endpoint, the CLI takes
the previous service's existing lock, checks that the socket is still absent
and keeps the lock until the switch completes. SDK discovery and Agent
execution run outside both locks.

Startup holds a private per-state lock and writes an immutable configuration
snapshot. A new service runs in a separate session with null stdin/stdout and a
private stderr log. Existing services are reused only after identity and audit
health checks. The launcher may start a replacement after a refused connection
and a successful probe of the existing service lock. The child owns recovery. Failed
startup cleans up only its own child. No supervisor is installed. `status` and
`stop` accept either `--config FILE` for the same resolver or an explicit socket.

The foreground launcher owns its generated settings and binding files. On Agent
exit it calls `release_instance`, cancels and drains that instance, and removes
its own generated files. Other instances and the daemon remain available. A
timed-out release leaves the instance draining and rejects new events; a later
release can finish cleanup without repeating event execution.

`Server` installs no signal handlers; its owner supplies a cancellation flag.
The `aw service serve` CLI handles SIGINT/SIGTERM, cancels active work and joins connection
and event workers. A successful `stop` reply acknowledges the request; wait for
the foreground process to exit before treating shutdown as complete. Executor
cleanup and filesystem synchronization are not hard real-time guarantees.

Normal shutdown removes the service's socket inodes and retains `service.lock`
and `journal/`. After a forced exit, direct and on-demand starts can recover
`aw.sock` and `io.sock` under an exclusive flock on the pre-existing, same-user,
singly linked mode-0600 regular lock file. Each existing endpoint must be a
same-user mode-0600 Unix socket that refuses a connection. The new service
publishes private endpoints and uses a new generation. It applies the
[audit retention limit](#audit-retention) and leaves interrupted events incomplete.

## Source entry points

- [User commands and local demonstration](../../../../../../docs/developer-guide/en/aw/local-service.md)
- [Public API](../../../../crates/aw-service/src/lib.rs),
  [Client](../../../../crates/aw-service/src/client.rs) and
  [Server](../../../../crates/aw-service/src/server.rs)
- [Runtime](../../../../crates/aw-service/src/runtime.rs) and
  [audit metadata](../../../../crates/aw-service/src/audit.rs)
- [Development checks](../../../../CONTRIBUTING.md#build-and-check)

## Boolean command projection

Custom hooks default to `aw-hook/v1alpha1`, with `operation: invoke` omitted
or explicit. The Host performs local admission and executes the configured
command directly for an event, without discovery/private-validation processes.
The Host accepts [extended replies](../../../../../../docs/developer-guide/en/aw/configuration.md#command-hook-replies) only with an explicit `reply: decision`.
By default, the command returns one JSON boolean. The Host projects all step effects and
its optional reason code on true, and no effects on false. It retains correlation,
shared budgets, once-only claims and ordinary immediate process-group cleanup.
The default format caps stdout at 32 bytes. In this format, nonzero exits, incomplete input, timeout,
oversized output and invalid booleans remain invocation failures. Package
configuration generation now emits this form; explicitly versioned structured
and native Providers retain their existing behavior.

The CLI composition root also provides `aw policy`, a built-in stdio Provider bridge
in the core payload. Its command reads a normalized event and returns one JSON
boolean. Private configuration declares the matched `observe`/`block` effect;
no security engine or rule is compiled into the service. The bridge supplies
all three existing Provider methods and echoes the correlated invoke digest.
These fields remain on `aw-provider/v1alpha2`; they are not exposed to the user
command. The digest binds content but does not authenticate Provider identity.

The command reuses `aw-exec` for literal argv, a pinned working directory and
Host-selected environment, limits and owned process cleanup. The command
budget includes bridge input parsing and shares the incoming invocation budget.
Method failures remain structured Provider errors, governed by step `on_error`.
Neither handshake runs the command. The launcher/adapters and their adoption
semantics are unchanged; a zero-Provider launch still binds to the shared
service, with no tool policy steps or per-tool AW records.

On structured transport failure, the Host uses `aw-exec::run_cooperative` to send
SIGTERM and allow 250 ms before forced group cleanup (with its existing separate
one-second verification budget). The bridge shares the CLI's stop-signal flag
with its ordinary `aw-exec::run`, which immediately stops the user command group
on cancellation, including descendants that ignore SIGTERM. Native commands and
successful exchanges retain immediate cleanup. Unexpected SIGKILL of the caller
and descendants escaping their group retain the executor's documented limits.

Instance observation starts only through `start_observation` (automatically called by
`aw run` when source configuration is present). The `started` outcome carries `pid`;
`exited` carries exactly one of `code` and `signal`; `failed` reports launch/readiness
failure without raw diagnostics. Status returns bounded observation metadata.
Release drains observation workers and returns their final metadata; the durable
run chain has its own audit key. See [evidence lifecycle](evidence-context.md#automatic-run-observation).

## Explicit instance policy updates

Supported resident and restricted reloadable `aw run` instances share
`EnableReload`, `AssociateProcess`, `BridgeLifecycle` and `UpdatePolicy`. Resident
children use immutable `ScopePolicy` snapshots; restricted bridges use `HookPlan`.
Service identity remains the
bootstrap digest; `expected_revision` addresses the instance Host's current
revision. Native request entry and the final update check share the instance
registry gate. Candidate Host preparation runs outside it. Busy updates never
queue, drain tools or activate after the response. Restricted bridges retain
completed event claims across updates; resident scopes retain their reclamation
and retired-identity protection. Evidence uses the owning Host snapshot.

The [policy reload design](policy-reload.md) defines the lifecycle, process
association, pinned entrypoints, manual acceptance and later attach/steer scope.

Roots can start observation before opening task scopes. Once scopes exist, the root
cannot start a new observer. Acknowledgement starts each task's configured observer
after its ownership and policy checks; closure drains reads and releases source
claims. Initialization failure cancels the acknowledged scope for maintenance
cleanup. Source identity and coverage retain the existing Adapter contract.

## Independent registration

`Operation::Registration` adds authenticated registration, query, Ready and release
without transferring application process ownership. Its types live in
`wire/registration.rs`; `runtime/registration.rs` coordinates the transaction.
The stable CLI envelope and integration sequence are defined in the
[independent instance contract](../../../../../../docs/developer-guide/en/aw/deployment/independent-instances.md).

The request key binds the application PID/start identity and client request ID.
Service authenticates direct-owner or direct-child Unix peers and retains a digest
of the complete registration input. A changed target, capability, cwd, environment
or candidate configuration under that key is a conflict. Each fresh key uses the same `bind_id` preparation
as `Bind`: Core preflight, Host discovery, Core admission and Host construction
consume the matching preparation evidence/resources. Configuration digest equality
does not share prepared resources across instances. The ordinary Adapter route
projection validates wiring constraints before Provider discovery. Optional
`config` carries complete configuration text validated against the daemon's
startup policy-update boundary. It selects the new instance's Host revision;
the binding retains the original service identity. Omitting it uses the daemon's
startup configuration.

An owned reservation is visible during preparation. Cancellation, owner loss and
connection loss reach its preparation flag. Successful preparation starts a
30-second native confirmation window; reply delivery does not confer Ready or
release the reservation. A failed response write leaves the registration queryable.
Ready commits under the instance/owner locks after a durable lifecycle record and
checks the exact immutable policy revision. Repeating the same registration or
Ready cannot renew its original deadline. Audit failure keeps admission closed
and the daemon retains its existing fail-stop behavior.

`Register` creates an ordinary factory root. After Ready, it admits task Scopes
and requires child Scopes for Hook execution. Workers must belong to the owner
process tree; Service authenticates each exact worker or direct CLI child on
existing instance operations, including legacy RPC paths. Each task retains an
immutable ordinary resident route snapshot through native cleanup.

`RegisterNative` is restricted to admitted Qoder/OpenClaw/Hermes command bridges. Ready
and process association remain owner-authenticated. Root callbacks require a peer
in that owner's process tree, and the stable bridge reserves complete native
requests and tools. Pending roots and unrelated callers cannot dispatch events;
ordinary SDK roots retain their Scope requirement.

Native preparation explicitly enables supported idle policy updates. Actual
native readiness confirms the bridge before update or work admission, and active
tasks or unfinished root requests keep updates busy. Registration alone does not
confirm native wiring or enable execution. Existing `aw run` and attachment
contracts retain their admission paths. See [native startup ownership](../architecture.md#application-owned-native-startup)
for the CLI/Adapter/Service preparation flow.

Release fences admission and reuses `release_instance`: cancel sibling scopes,
wait for Provider workers and descendants, then drop Host resources. Maintenance
uses the same path for owner death and unconfirmed expiry. Clients retain original
native task ownership until their native work drains; Service never signals the
application process. Retained terminal records prevent duplicate preparation for
the entire daemon generation. The bounded 4,096-key registry rejects new keys at
capacity and does not evict replay fences. A new daemon generation requires an
explicit new registration.
