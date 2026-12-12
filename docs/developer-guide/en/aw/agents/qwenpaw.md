# QwenPaw

[中文版](../../../zh/aw/agents/qwenpaw.md)

For application-owned startup with explicit native fallback, see the [Python SDK](../deployment/python-sdk.md).

Run source examples from `src/aw`; build AW with the [integration tutorial](../integration.md) first.

## Start QwenPaw

In a managed 2.2.2.post1 resident reply, Scroll reports `compact.before` once
before folding eligible completed-turn tool results or summarizing a nonempty
middle on automatic pressure. A pressure check alone stays silent. The built-in
AgentScope strategy reports a nonempty history split before summarization with
an unknown trigger. Both paths use the current native `reply_id` when available. Manual commands outside
the reply, forced Scroll eviction, custom managers and independent SDK profiles
are outside this coverage.

The verified baseline is QwenPaw 2.2.2.post1 with AgentScope 2.0.10. Install QwenPaw
with its compatible dependencies and initialize its model configuration through
QwenPaw. AW records the installed version and checks the plugin, middleware and
native task lifecycle interfaces for other releases. The example uses `argv: [qwenpaw, app]`. Set
`QWENPAW_WORKING_DIR` to the existing initialized absolute directory. Ordinary
launches through recognized absolute pip/uv console scripts, including uv relocatable
entrypoints, register AW through
the native Registry from a private temporary package. This avoids the filesystem
plugin loader's module sweep and leaves the workspace plugin directory untouched.
AW owns this integration and its cleanup; it does not appear in QwenPaw's
filesystem plugin inventory. Custom entrypoints, `--reloadable` and external
startup integration retain the native plugin loader. Each installation has its
own `aw-native-<uuid>` directory and manifest ID, preserving user-owned
`aw-native` plugins and settings. AW leaves `config.json` loading and native MCP updates to
QwenPaw. Native factory arguments are forwarded unchanged, and tool generators
finish cleanup before their terminal result reaches the Coordinator.

Ordinary launches verify resident middleware on each constructed Agent and open
an acknowledged task scope. Before Hooks run forward; after Hooks unwind in
reverse. The host controls native tool concurrency. Offloaded tools keep their
scope until native generators, Hooks and background completion callbacks finish.
Background HTTP output and next-request hints become visible only after all required
native callbacks succeed. Denials retain policy text and Tokenless retry arguments.
Completed invocations retire their state, allowing long sessions to continue
within the bounded active-call limit.

After Hooks receive redacted terminal `ToolResponse` objects, including AW-denied
results. The application credential extension supplies one private execution
lease per Agent reply, shared by that reply's tools, and owns its cleanup; see
[Private execution leases](../../../../../src/aw/docs/design/en/adapters/private-execution.md).
Redactors must be idempotent across repeated delivery/Hook checks.
Authorization binds the checked arguments. With only an applicable after policy,
native middleware may stage input before dispatch. AW then binds the execution
copy. If a selected replacement Provider fails under `on_error: report` and AW
can verify the completed callback, the tool returns a fixed error without the
original output. The Agent can continue. A before `block` denies execution. For structured
Providers and boolean Hooks, after `withhold_result` prevents unverified result
delivery and later dispatch. This action is admitted only on ordinary resident
launches. Strict after processing withholds streaming chunks for matching tools.
Task-private execution also withholds intermediate chunks until terminal redaction.
After checks and cleanup, a foreground tool emits its reviewed final body as one
chunk to the native Agent, which produces tool output events before consuming the
terminal result. Ordinary text is preserved; sensitive text uses the replacement.
Failed checks and cancellation do not publish unverified content. Tools without
withholding keep native streaming; background output retains the callback boundary above.
For public side attachment, see [Python SDK recovery](../deployment/python-sdk.md).
For managed launches, native Hook or lifecycle failures fence the Agent even when AW steps use `report`.
Restart the failed Agent after correcting the cause. Cleanup timeout or uncertain finish/release acknowledgement fences
new requests process-wide and requires a worker restart. Credentials remain owned
until native work is confirmed drained. Shutdown shares one ten-second budget
with nested cleanup, including cancellation. Event budgets must be
1..55,000 ms;
ask/approve directives remain unsupported. Native permissions run before these
callbacks; external execution and earlier permission denials have separate native
paths.

The startup receipt confirms plugin loading; each Agent additionally passes the
actual installation guard before its request starts. Use App/API after the native
Hooks ready message. ACP/TUI and multi-worker launches remain rejected.

Use `--reloadable` only when downstream acting middleware preserves the tool name and call ID.
AW selects protection at middleware entry. Redirecting an alias to another tool later can expose
its chunks and final result. Resolve aliases before AW, or use resident mode for dispatch identity checks.

For reloadable result replacement, upgrade the Service, CLI and plugin together
and restart the App. Matching tools publish reviewed output after completion.
An unconfirmed result becomes a tool error. Other tools keep native streaming.
`--reloadable` retains its separate request-idle update contract. Ordinary
launches provide resident child scopes, long-session retirement and explicit
updates between fully drained replies. A reused Agent reads the active policy
for each new reply after reservation. App startup confirms update readiness before
the first reply; startup policy remains active until an update succeeds.
Each acknowledged reply scope owns bounded native callback observation and drains
it before close. Verified native identity can query the configured evidence source;
a missing or unavailable source leaves explicit gaps and unknown coverage.

```bash
QWENPAW_WORKING_DIR=/absolute/qwenpaw-home target/debug/aw run \
  --config crates/aw-service/examples/aw.qwenpaw.yaml --agent qwenpaw \
  -- --host 127.0.0.1 --port 8096
```

The [neutral QwenPaw example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.qwenpaw.yaml)
runs commands before and after tools; it installs no security policy. Use the
same `aw-provider/v1alpha2` policy configuration across supported adapters.
The native Hook output dialect and event coverage remain framework-specific.

An ordinary configuration with no Providers or event steps still installs
resident admission and cleanup middleware.
The shared sec-core Provider also supports [Skill validation before loading](../providers/sec-core.md#validate-skills-before-loading). Configure `check_skill` on `tool.before` for the native `Skill` tool and authorize its canonical source directories in the daemon.

AW recognizes standard CLI entrypoints by Python syntax, allowing installer comments,
quote styles and formatting. UV relocatable entrypoints use the interpreter beside
the resolved console script. Probing and managed startup share this recognition
result. Literal installed versions use the same interpreter and import path without
importing App configuration. Custom entrypoints and nonliteral versions retain the native
`--version` probe within the same five-second budget. Native Hook installation
and readiness checks retain the native interfaces. Managed console
launches execute the original script in the same interpreter and process, with
its original arguments and import precedence. User plugins keep their native
loading and isolation. Requests arriving before the acknowledged startup receipt
wait up to 30 seconds before Agent construction. This boundary is installed
before the console script runs, covering requests during Hub initialization
before the first plugin phase. Construction also requires the resident middleware
installation guard. AW module imports begin in
the native plugin initialization phase, before Agent loading. Initialization
failure stops the App; a missing or mismatched receipt blocks Agent construction.

For QwenPaw 2.1.1b3, managed startup uses libc `realpath` for existing paths
in the native plugin isolation sweeps. Missing or unresolved paths retain native
normalization. Resolution is uncached, so plugin reloads observe changed symlinks;
module eviction and import isolation remain owned by QwenPaw. Other versions
keep their native path implementation. Repeated installation reuses the same
wrapper. If ctypes or the required libc symbols are unavailable, startup keeps
the native normalizer; errors during native path resolution still propagate.

## Check model requests

For an ordinary resident `aw run` App, use QwenPaw 2.2.2.post1, AgentScope
2.0.10, OpenAI Python 2.33.0 and HTTPX 0.29.0. Select the OpenAI provider's
`OpenAIChatModelCompat` with its default asynchronous client for the primary
and any fallback model. Use a direct Chat Completions endpoint. Redirects
are disabled for checked sends.

Enable `model.before_request` for this Agent. To require a decision, set
`required: true` on the event and configure a matching Provider step with
`effects: [observe, block]` and `on_error: block`. An explicit denial stops
the attempt and its fallback. With `on_error: report`, a recorded Provider
failure can still allow the send.

Each send exposes the API, selected model, request ID, attempt number and
SHA-256 of the serialized body. The body stays with the native client.
QwenPaw keeps its native token accounting, retry and fallback behavior.
If a stream fails before the first token, each retry or fallback send is
checked again with the same request ID and a new attempt number.
Disabling the event restores native delivery on the next reply.

Coverage is limited to the resident Agent's main reply through `_call_model`,
including its retries and fallback. Compression summaries, title generation
and independent background clients outside that path are out of scope, as
are `--reloadable`, SDK attachment, custom clients and other APIs.

## Separate HTTP startup and first protected work

Measure launch-to-HTTP, HTTP-to-Agent-ready and first-Hook latency separately.
An HTTP listener can precede Agent and plugin startup; its availability alone
does not establish that protected requests can run.

For deployments using the [sec-core first-use barrier](../providers/sec-core.md#overlap-backend-and-agent-startup),
the external supervisor can remove backend health from the App launch prerequisite.
On a CPU-limited container, start scanner prewarm after the HTTP milestone to
avoid competing with the App's early imports, or initialize capabilities on first
use. Warm only capabilities referenced by the active policy. HTTP startup is
then independent of backend readiness; required Hook installation, policy
admission and the actual check still precede protected model or tool work.
Starting the backend or prewarm at that milestone belongs to the supervisor;
`aw run` does not schedule or own those external processes.
If App initialization itself performs protected operations, start the backend
independently of HTTP availability so those operations cannot wait on a backend
whose startup requires their completion. Defer only explicit scanner prewarm in
that case; the first actual check still initializes its required capability.

## Keep the native App startup command

For an initialized QwenPaw installation in a dedicated Python environment, install
AW's startup module once and restart the App. Configure the `qwenpaw` target's
`argv` to match the executable and arguments you normally use, including host and
port. Start the AW service with the same `aw.yaml` first.

Run setup from the directory containing `aw.yaml`. Replace the Python path with
the interpreter in the dedicated QwenPaw environment:

```bash
QWENPAW_PYTHON=/absolute/qwenpaw-venv/bin/python
AW_STARTUP_DIR="$("$QWENPAW_PYTHON" -c 'import sysconfig; print(sysconfig.get_path("purelib"))')"
aw instance setup --agent qwenpaw --directory "$AW_STARTUP_DIR" > aw-startup.json
export AW_INSTANCE_BOOTSTRAP="$(python3 -c 'import json; print(json.load(open("aw-startup.json"))["environment"]["AW_INSTANCE_BOOTSTRAP"])')"
export QWENPAW_WORKING_DIR=/absolute/qwenpaw-home
qwenpaw app --host 127.0.0.1 --port 8096
```

Keep the returned startup environment in the application's service or shell
configuration. Setup creates a `.pth` activation file in the explicitly selected
environment and preserves any existing `sitecustomize`. The selected directory
must belong to the current user and disallow group/other writes. Setup refuses
to overwrite existing activation files. The App prepares its own
instance, loads the ordinary resident plugin from AW's private assets, and confirms
readiness after native plugin startup. Requests arriving before that confirmation
cannot build an Agent. A different native command fails before App startup.

Edit `aw.yaml`, pause dispatch and update from another terminal:

```bash
aw service status --config aw.yaml
aw update --agent qwenpaw
```

The ordinary input, tool, strict-after and reply cleanup boundaries remain active;
the native App, user plugins and MCP configuration keep their existing ownership.
Policy activation waits for replies and cleanup to drain. Graceful shutdown releases the
instance and its temporary plugin assets. Stop the App before removing the exact
setup files listed in `aw-startup.json`, then unset `AW_INSTANCE_BOOTSTRAP` and
restart to remove this integration. This startup route supports one native App
process; ACP, TUI and multiprocessing require separate integration.

Stock QwenPaw 2.2.2.post1 can publish stale MCP permissions after a policy update
has been acknowledged. Native permission hot updates require a version containing
the [driver publication fix](https://github.com/kongche-jbw/QwenPaw/commit/6e7fb8a19ce61eca3b8dbc86d1818fc94b7252a8).
The verified [2.2.2.post1 backport](https://github.com/kongche-jbw/QwenPaw/commit/099f645819218256364e7d63ae35dce21e383bda)
is an unreleased Preview: both native and AW-managed Apps retain deny during
concurrent reload, with no denied server-side tool effect, and subsequent normal
reload recovers. New calls after policy acknowledgement use the latest policy;
already-authorized in-flight calls may complete.

Stop the App, install a complete wheel built from that fixed revision in its
dedicated environment, then restart. Use QwenPaw's
[wheel build script](https://github.com/kongche-jbw/QwenPaw/blob/099f645819218256364e7d63ae35dce21e383bda/scripts/wheel_build.sh)
to retain Console assets. With an unpatched version, keep native MCP configuration
and permissions unchanged while the App runs; make changes after exit, verify
persisted configuration, then restart.

`aw update` changes AW policy at the reply idle boundary. AW
`tool.before` denial protects subsequent calls that pass through its Hooks;
the QwenPaw fix supplies native driver concurrency control.

## Present single-use tool approvals

An application that builds its own QwenPaw 2.2.2.post1 agents with AgentScope
2.0.10 can install `QwenPawApprovalPlugin` from the Python adapter wheel.
Select `qwenpaw-tool-approvals` when generating the deployment descriptor.
Enable `permission.request` for MCP Driver tools that require native approval,
or configure a `tool.before` Provider step with the `ask` effect. The event's
`approval_timeout_ms` sets the deadline for the human decision.
Give each prompt a disjoint set of tools. For example, select
`native:qwenpaw:fixture__record` for the Driver permission event and `native:qwenpaw:record`
for the Toolkit approval step. An omitted selector matches every tool. Descriptor
generation, Service registration and policy updates reject overlapping prompt
selectors after applying the event and step filters.

```python
from aw_sdk_qwenpaw import QwenPawApprovalPlugin

plugin = QwenPawApprovalPlugin.from_config(
    config_file, descriptor_file=descriptor_file,
    on_approval_requested=present, tool_cwd=effective_tool_directory,
)
plugin.register(api)
```

Register once per App before constructing agents. The host supplies
`effective_tool_directory(tool, arguments)` from the concrete tool's execution
configuration. Return its absolute directory, return `None` for a
directory-independent tool, or raise when the directory cannot be determined.
The host's `present(request, cancel_event)` must route the request to the
authorized user for `sessionId`. Display `toolCall.rawInputJson`, the call ID,
tool name, directory and reason, then return `allow_once`, `reject_once` or
`cancelled`. Withdraw the prompt when the cancellation event fires.

Use the built-in `OpenAIChatModel` for both the primary model and any fallback.
The plugin must be the only model-call middleware. It checks the model on each
attempt and records its original argument strings, including streamed calls.

Use a static Toolkit for foreground calls. An ordinary tool matched by an
enforcing `ask` step implements `ToolBase.call` and uses the standard
`ToolBase.__call__` with an empty tool middleware chain. Other tools keep
their native dispatch chain.
If a native confirmation parks the reply, resume it in the same session to
check the remaining Toolkit calls against their original model arguments.
Registered MCP `DriverCapabilityTool` objects use their native gate. Only the
AW presenter can grant a participating Driver request. Console lists and
push messages continue to show ordinary native requests. A native denial,
session stop or timeout still cancels a managed request.
Install a single AW dispatcher. The native ToolCoordinator may wrap
the approval middleware. For a matching enforcing Toolkit `ask` or an actual
Driver approval request, the plugin checks the original model argument text against
the final call and the Toolkit parser. A rounded decimal, a changed
tool or an unverified directory stops the call. Driver records bind the
session, root session, agent, channel and user before the host resolves them.
Shadow and ordinary policy steps keep Service filtering and native tool dispatch.
External execution, state injection,
dynamic MCP discovery, skill loaders and post-permission input replacement
fall outside this profile.
