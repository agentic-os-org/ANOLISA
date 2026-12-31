# QwenPaw App adapter

[中文版](../../zh/adapters/qwenpaw-adapter.md)

AW manages QwenPaw App tool invocations through native middleware and
Coordinator interfaces, verified with QwenPaw `2.2.2.post1` / AgentScope `2.0.10`. Ordinary
`aw run` admits each Agent request into the shared SDK task scope. Native
permissions, scheduling and model configuration remain owned by QwenPaw.

## Application-owned attachment

The [lifecycle contract](../architecture-boundaries.md#lifecycle-ownership)
limits the configured public attachment to one request Scope. A tool-only
request may start reasoning before attachment. The first protected boundary
allows a bounded startup wait. After timeout or a successful attachment,
unavailable requests return a local tool refusal until the controller reconnects.
An enabled input check can still refuse an unchecked submission.

Once a Task has a verified policy, loss of its remote watch, invocation ledger
or callback leaves native cleanup in place. AW denies required checks that
cannot run and hides unverified protected output, including intermediate
chunks. Unrelated tools keep working under that snapshot. A fresh reply obtains
its own policy. Failure to confirm remote release retires the drained Task
from dispatch and leaves release with the SDK controller.

The process-wide cleanup fence described below applies to managed execution
and private credential ownership. Public SDK requests do not consult it.
Native assembly, identity and drain checks still protect the affected resources.
An Agent with live native work cannot reuse that work as a fresh request.

## Admission and identity

The App startup receipt confirms plugin loading. Before an Agent is returned by
`AgentBuilder.build`, AW verifies its actual reply and acting middleware lists.
The native middleware assembly guard requires exactly one resident middleware
and one Coordinator. A required factory exception, skipped middleware or missing
Coordinator rejects construction even though QwenPaw logs and skips ordinary
plugin factory failures. The resident middleware runs before the Coordinator.

QwenPaw 2.1.0 exposes the conversation ID as `agent.state.session_id`. The plugin observes `session.start` at the first admitted `on_reply` for that ID. It shares the set of observed IDs across Agent middleware factories for the plugin lifetime. A tool-free reply can start a session.

Each request acquires an acknowledged child scope through the same CLI transport
and service invocation ledger used by Claude SDK. Each native dispatch receives
a fresh UUID in `aw_invocation_id`; `tool_call.id` retains QwenPaw's original ID.
The service correlates the UUID, and the adapter retains only active native
ownership records. Arguments are compared exactly at the native execution
boundary, including integers above `2**53`, before the shared wire normalization.
Admission uses the native Toolkit parser and tool schema, including native empty
input and repair semantics. The Toolkit parser corroborates the effective mapping
again immediately before dispatch. If the invocation identity is intact and the
arguments differ before execution, AW skips the tool and returns an error for that
call. Foreground clients receive the reviewed error text once as a final chunk,
and the model receives the tool response so it can continue the same turn.
An identity change or an argument change detected after execution fails the owning
Agent. Stale callbacks and retired scopes cannot dispatch. Nested Toolkit calls
use their own arguments after the outer dispatch guard is consumed.

When no configured pre-tool step selects a public native call, application
middleware may prepare an execution copy for an after-tool policy. AW binds
the prepared arguments immediately before dispatch and uses them for the
result check. The Coordinator retains its original request. A selected
precondition, MCP binding or private execution still pins the admitted input.
If input exceeds the registration limit, AW denies a required input check
locally. An ordinary post-only call can run, with its result withheld if a
selected output check cannot be performed.

A request scope stays alive while any tool is offloaded. Completion retires the
invocation after the native stream, native Hooks and Coordinator cleanup finish.
The final request release waits for its active invocations. Sequential completed
calls release their ledger entries; the historical 512-call accumulation limit
applies only to the legacy reloadable path. Active saturation rejects new work;
a later call can enter after existing work drains.

## Model dispatch

A selected resident reply temporarily wraps that Agent's `_call_model` and
appends the final `on_model_call` middleware. The shared AgentScope transport
binds each buffered Chat Completions POST to one inference. The reply's
acknowledged Scope runs the ordered `model.before_request` steps against the
body digest and request metadata before dispatching the same request.
The App factory wraps the OpenAI model in token recording and retry layers,
with an optional fallback chain. The middleware copies those layers for each
inference and binds a checked client to each OpenAI leaf. Clients remain
available until stream consumption ends so native stream retries and
fallback sends go through the same checks. A refusal stops both paths.
The reply restores its original bindings on completion, denial or
cancellation. See the [verified stack and limits](../../../../../../docs/developer-guide/en/aw/agents/qwenpaw.md#check-model-requests).

## Native results and cancellation

Before Hooks run in configuration order. After Hooks run in reverse registration
order, preserving the existing final replacement ordering. An AW denial produces
a native denied `ToolResponse` and runs the admitted after Hooks without entering
the native tool. Resident transport preserves denial text, including Tokenless
retry arguments and native command explanations. Native permissions still execute before acting middleware.

The Coordinator's native producer is wrapped through `_run_tool_with_hooks`,
`_begin_offload`, `_finalize_completed` and `_supervise`. AW joins shielded native
after-Hook tasks, holds terminal responses until generator exhaustion, and keeps
an offload's ownership through background processing and completion callbacks.
Background results stay in a private completion entry until the processor and all
completion handlers succeed. Handlers receive that entry with the original context,
task and stream. The tool closes that native stream after its Hooks drain, so a
completion handler can join readers started by an offload handler. Public output
subscribers receive SSE `done` after the result is published or the failed entry
is removed. Offload notification callbacks are part of this publication barrier.
Failed callbacks publish neither cached output nor hints. Publication commits the
validated result before ledger retirement: a later finish/release failure fences
future worker activity while already-committed output remains readable.
Native shutdown and nested cleanup share one ten-second deadline, including
cancellation drain. Concurrent retirement paths share one finish acknowledgement;
failed acknowledgements fence the worker. Local credentials are released after
confirmed native drain even if the service acknowledgement fails; unfinished native
work retains its lease and blocks new worker admissions.
Public `reply_stream.aclose()` and `agent.close()` join interrupted foreground work
before releasing its scope. Cancellation of the waiter propagates to the current
request after successful cleanup. A fresh Agent in the same worker remains
admissible. Failed cleanup or an expired cleanup deadline stops worker admission.
Normal request closure preserves offloaded work until
its original callbacks complete. Offload and completion callback exceptions are
sanitized before native logging and mark the owning request as failed.

For an audited Provider failure under `on_error: report`, an SDK observer
records the failure and processing continues. A failed result replacement
discards the unchecked response and delivers a fixed tool error to the model
and foreground stream. The next tool can run in the same reply. During lazy
SDK attachment, a timeout before task admission returns a tool error without
dispatch. Cancellation, uncertain ownership and cleanup failures keep their
existing isolation boundaries.

Explicit `withhold_result` still enforces strict delivery. A failed strict
check can stop subsequent dispatch. Reloadable and native-command steps
cannot request this action. `tool.after block` is invalid.
Event and step selectors jointly determine which tools withhold streaming chunks.
Public attachment can skip an entire tool event when no check or observation
matches. Managed execution retains its registered callbacks. Once an event
opens, every configured callback reaches the Host so skipped steps advance
ordered execution. If a matching strict check cannot be registered
because the input is too large, AW stops dispatch before execution. Transport failure before the Host confirms a skip retains the admitted
failure action, including withholding; local stream selection does not waive it.
Supported text replacements retain the response envelope, state and structured fields.

The Coordinator awaits the native `before` callback before dispatch. A
`PermissionError` without an OS error number signals a refusal. The tracked
task returns a private marker so the later join completes normally. The
adapter raises a fixed refusal to the Coordinator outside the task. This
keeps exception details out of native logs and sends the error through the
same result checks as other dispatch refusals.

In managed execution, other native Hook, ownership and cleanup exceptions fence the Agent.
This deliberately strengthens QwenPaw's log-and-continue behavior: an uncertain
credential finalizer or original Hook cannot become a successful result through
an exception-swallowing boundary. Other native Hooks retain their order and normal
results. A cleanup deadline cancels and briefly joins owned work, then retains an
unfinished task until its eventual exception can be consumed; it never waits
without a deadline. A cleanup deadline also fences new requests and dispatches
process-wide, including newly constructed Agents; restart the worker after
correcting the cause. Other native Hook failures fence their owning Agent.

## Task-private execution extension

The versioned lease fields and explicit consumer requirements are defined in
[Private execution leases](private-execution.md).

An application may supply `ctx.aw_execution_factory`, an async context manager
that yields `PrivateExecution`, and declares `ctx.aw_environment_version = 1`.
Its native tool subprocess boundary consumes `execution_environment()` explicitly
as `env=`. The context-local environment follows Coordinator-created tasks;
AW never writes task credentials to `os.environ`. Missing declared native
support rejects admission before opening a scope.

The lease provides a separate Hook environment and a result redactor. Result
redaction precedes native after Hooks, external AW Hooks and supported output
processing. Private leases withhold intermediate chunks from both public replies
and native stream subscribers, including report-mode requests. Redaction sees
the accumulated terminal response so a secret split across chunks stays private.
The redactor must be idempotent: applying it again to already-redacted content
must preserve that content. Multiple owned delivery and Hook boundaries apply it.
The redactor must preserve authorization-bearing tool arguments;
changing them rejects the call. Put credentials in the private environment.
Lease cleanup runs after task drain on success, denial, failure or cancellation.
AW clears its environment and secret dictionaries. Credential-file creation,
process-owner-loss cleanup and application deployment integration belong to the
application's lease implementation and require its separate acceptance.

## Entrypoints and compatibility

Each launch owns a separate `plugins/aw-native-<uuid>` directory and manifest ID.
Existing `aw-native` plugins and their settings remain untouched. The native App
loads `config.json` and retains its own defaults, validation and update behavior;
AW does not parse or rewrite that file. Cleanup removes only the owned directory.
Attachment records retain the generated ID for native API installation and
removal; existing fixed-name attachment records remain removable. Use an initialized absolute
`QWENPAW_WORKING_DIR` and the App/API entrypoint. ACP, TUI and multiple workers
remain outside this adapter's admission contract.

Before downgrading AW, detach caller-owned App attachments with the version that
created them. For an AW-owned launch, stop the App and let AW remove its temporary
plugin before switching binaries.

Use `--reloadable` only when downstream acting middleware preserves the tool name and call ID.
AW selects protection at middleware entry. Redirecting an alias to another tool later can expose
its chunks and final result. Resolve aliases before AW, or use resident mode for dispatch identity checks.

For `--reloadable`, the tool-start receipt carries the active replacement selectors.
The tool claim pins that revision. Only matching tools hold intermediate, error
and interrupted chunks until native cleanup. The bridge publishes one reviewed
chunk and the final response. A completed check may explicitly preserve the
original text. A failed or unconfirmed check, including a stream without a final
response, produces a fixed tool error. Observer-only and unrelated calls keep
native streaming. This covers output delivered through the acting middleware.
Upgrade the Service, CLI and plugin together and restart the App before enabling
replacement. Older plugins can publish chunks before the callback runs.

`--reloadable` retains the previous whole-request/tool busy tracking and policy
update behavior. Its binding cannot open resident child scopes; attempting to
combine both modes fails explicitly. Each acknowledged ordinary resident scope
starts its configured bounded observation and releases source claims on close.
Native callback association uses the existing QwenPaw identity checks; unavailable
source queries retain unknown coverage. Reloadable evidence behavior is unchanged.

Native permission denials and externally executed tools complete before acting
middleware and therefore produce no AW tool callbacks. A zero-step ordinary
configuration still installs the resident admission and cleanup middleware.

## Validation

The every-PR `qwenpaw` Rust target loads the actual staged plugin through
`AwPlugin.register`, its factory and installation guard, then exercises `aw run`,
configuration admission, Scope CLI, service and Provider. Its native framework
doubles isolate launcher wiring: withholding failure, report continuation,
before denial, registration failure, cleanup and reloadable rejection. Actual
pinned-framework lifecycle semantics are covered separately below.

`native_resident.py` exercises the installed AgentScope acting chain, QwenPaw
Coordinator and actual middleware assembly. Its transport double isolates native
ordering, strict Post failure, cancellation, offload completion, input integrity,
private environment/redaction, saturation recovery and 1,025 sequential calls.
`native_resident_service.py --bin <directory>` exercises the same Coordinator
through the real Scope CLI, service and Provider for denial and completed drain.
The native inventory retains the earlier middleware, reload and App suites.
`native_app_reload.py` also runs ordinary resident App turns against a local
model, comparing native and AW behavior in the same profile. It checks user
plugins, native configuration bytes after native initialization, policy switching,
uncovered file-tool success/error, and dynamic MCP creation, environment updates,
native denial and removal. Native initialization may normalize its own schema;
the comparison records that behavior before installing AW.

Middleware construction forwards native factory arguments unchanged. Before
publishing a final response or error chunk to a Coordinator that stops pulling
at that item, AW exhausts and closes the underlying tool generator. This keeps
cleanup before after-Hooks, delivery and scope release across both consumption
styles. Admission continues to verify actual seams rather than version strings.

These deterministic tests use no model credentials. Full App deployment,
application credential lifecycle, real security backend composition and production
traffic acceptance remain separate checks on the complete SDK/MCP integration.

## Source references

The original plugin integration was based on pinned QwenPaw commit `3822ec7`:
[plugin API](https://github.com/agentscope-ai/QwenPaw/blob/3822ec7173d17cf37c8a02f51d3ed5628079e86e/src/qwenpaw/plugins/api.py),
[App startup](https://github.com/agentscope-ai/QwenPaw/blob/3822ec7173d17cf37c8a02f51d3ed5628079e86e/src/qwenpaw/app/_app.py),
[AgentBuilder](https://github.com/agentscope-ai/QwenPaw/blob/3822ec7173d17cf37c8a02f51d3ed5628079e86e/src/qwenpaw/runtime/builder.py).
Current resident acceptance uses the installed `qwenpaw==2.2.2.post1` and
`agentscope==2.0.10` distributions declared in `tests/native-matrix.json`, including
`qwenpaw.tool_calls`, `qwenpaw.agents.react_agent` and
`agentscope.tool._toolkit`. Revalidate these native seams when changing those pins.
