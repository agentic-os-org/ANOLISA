# Application-owned Python SDK

[中文版](../../../zh/aw/deployment/python-sdk.md)

Use `anolisa-aw-sdk` on Linux with Python 3.11+ when a Python application owns
startup, configuration, permissions, and scheduling while sharing AW policy and
lifecycle control. The core wheel includes `Instance`, `Task`, `Admission`,
`TaskScope`, Deployment Descriptor loading, cooperative control, and the
framework-free Source Runtime (`aw_sdk.sources`). Framework integrations ship as
separate optional wheels (`anolisa-aw-sdk-qwenpaw` and `anolisa-aw-sdk-claude`).
Install AW and Providers separately and run the Service under the application
user.

> [!IMPORTANT]
> Build AW from the same candidate revision as the Python wheels. Earlier AW
> releases without `aw-sdk/v1` reject connections, and cooperative control also
> requires `aw-sdk-control/v1`. These wheels do not upgrade AW.

For the full 8-package matrix, `aw_sdk.sources` opt-in rewrites (`replace_input`,
`replace_result`, `withhold_result`), strict output isolation, bounded stream
buffering, `snapshot_arg`, and direct `task.emit` callbacks, see
[Runtime SDK integration](native-sdk.md#framework-free-integration).

| Package | Role | Primary import | Descriptor profile |
| --- | --- | --- | --- |
| `anolisa-aw-sdk` (core) | Transport, `Instance`/`Task`/`Admission`/`TaskScope`, Descriptor loader, cooperative control, `LanguageSource` | `aw_sdk`, `aw_sdk.sources` | — (`adapter: sdk`) |
| `anolisa-aw-sdk-claude` (optional) | Resident Claude Agent SDK worker | `aw_sdk_claude` (`ResidentClaude`) | `claude-resident-hooks` |
| `anolisa-aw-sdk-qwenpaw` (optional) | QwenPaw native plugin and deferred after-only plugin | `aw_sdk_qwenpaw` (`QwenPawPlugin`, `AfterOnlyPlugin`) | `qwenpaw-installed-native-hooks` |

## Zero-adapter Python Agent (`aw_sdk.sources`)

1. Install only `anolisa-aw-sdk`.
2. Add an `adapter: sdk` target named `app` to `aw.yaml`.
3. Start `aw service serve --config /absolute/aw.yaml --state-dir /absolute/private/state`
   (matching the private state directory in `aw.yaml`) and export its printed
   semantic socket (`io.sock`) as `AW_SOCKET`.
4. Instrument your Agent's input and tool methods:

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

If the Service rejects an SDK callback with `event_size_limit` or
`native_input_limit`, the Python SDK raises `AwError` with `code` set to
`input_limit`. For `tool.before`, the instrumented tool does not run.
Reduce the input size before you try again.

For resident Claude Agent SDK workers (`anolisa-aw-sdk-claude`,
`ResidentClaude.from_config`, `--profile claude-resident-hooks`, and
`aw connect --sdk-pid`), see the [Claude SDK guide](../agents/claude-sdk.md).

## Install and integrate

1. Install the core wheel and only the optional framework adapter wheel your
   application uses:

```bash
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk-0.3.2-py3-none-any.whl
# Optional framework adapters (install only when needed):
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk_qwenpaw-0.3.2-py3-none-any.whl
python3 -m pip install /absolute/artifacts/anolisa_aw_sdk_claude-0.3.2-py3-none-any.whl
```

Importing `aw_sdk` loads no Agent framework, and the core wheel contains no
binary, policy engine, or framework-private adapter source. For direct
integration, construct `Instance` with an absolute `endpoint`, configured
`target`, native `capabilities`, explicit `availability`, and an
`install(routes)` callback (optional: `cwd`, `environment`, `config`,
`timeout_ms`, `reconnect_ms`). Match `cwd` to the native Agent's directory.

Each Python `Instance` can run up to four synchronous `on_approval_requested`
callbacks at a time. Return promptly when the cancellation event is set.
A cancelled callback keeps its slot until it returns, even after a restart
with `stop()` and `start()` or a reconnect. If all four slots are in use,
new prompts wait for a free slot.

### Mark a synchronous profile tool

For an admitted `call: "sync"` tool, use
`ProfileSource.probe(profile, thread_carrier=carrier, session_epoch=epoch)`.
The host owns the `SessionCarrier` or `TidCarrier`. Set `epoch` to the dispatch
epoch or a synchronous function of the session ID. Return a completed result.
Python rejects awaitables and iterators with `source_target_call_shape_mismatch`
after it restores the thread marker. Native fallback and asynchronous or
iterator targets skip marking. See the [profile tool contract](native-sdk.md#mark-synchronous-profile-tools).

### Run file operations on a dedicated Python thread

Copy [tool_worker.py](../../../../../src/aw/sdk/python/examples/tool_worker.py)
into your application. Configure [TidCarrier](../providers/sec-core.md#attribute-custom-sdk-tools)
and verify that the session policy is active. Use an acknowledged SDK `task`,
the original dispatch `session_id` and `epoch`, and an authorized `Path` named
`path`. Keep the same worker for successive calls.

```python
from tool_worker import tool_worker

with tool_worker(carrier.run_tool) as run:
    text = await run(task, session_id, epoch, path.read_text, encoding="utf-8")
```

The worker copies the caller's context and sets the marker on the thread that
opens and reads the file. Pass a bounded synchronous operation. Include any
private path checks in that operation. Keep the Task and locks until the call
returns or raises. Cancellation removes queued work and waits for active work
to finish. If the carrier fails, the worker stops and cancels queued calls.
Check the carrier and policy before you start a new worker.

### QwenPaw plugin setup

1. Install `anolisa-aw-sdk` and `anolisa-aw-sdk-qwenpaw` (legacy `aw_sdk.qwenpaw`
   forwards to `aw_sdk_qwenpaw` when installed).
2. Copy `share/anolisa-aw-sdk-qwenpaw/examples/qwenpaw/` into a new native
   plugin directory, enable `plugins.aw-sdk`, and set `AW_CONFIG` to the
   absolute path of `aw.yaml`. Keep `qwenpaw app`, your model, permissions, and
   other plugins unchanged; use only one AW integration per App.
3. Configure an explicit private `daemon.endpoint` or `daemon.state_dir` in
   `aw.yaml`. Pass `target` if `aw.yaml` has more than one `qwenpaw` target.
4. Load the plugin using either offline CLI parsing or a deployment-compiled
   [Descriptor](native-sdk.md#deployment-descriptor)
   (`--profile qwenpaw-installed-native-hooks`). Neither path starts AW or
   `sec-core`:

```python
from aw_sdk_qwenpaw import QwenPawPlugin

plugin = QwenPawPlugin.from_config("/absolute/aw.yaml")
```

```python
plugin = QwenPawPlugin.from_config(
    "/absolute/aw.yaml", descriptor_file="/absolute/aw-qwenpaw.json"
)
```

   The Descriptor path verifies exact configuration bytes without invoking `aw`;
   any Descriptor error fails initialization before middleware registration.

5. Optional startup acceleration for verified QwenPaw `2.1.1b3`: importing the
   plugin automatically accelerates subsequent plugin isolation paths without
   starting services. To cover all plugins from process start, call
   `prepare_runtime()` before QwenPaw loads plugins (safe to call repeatedly;
   active until process exit; returns `True` if installed):

```python
from aw_sdk_qwenpaw import prepare_runtime

accelerated = prepare_runtime()  # Before QwenPaw starts loading plugins.
```

   To restore the native resolver, disable the AW plugin, remove any explicit
   `prepare_runtime()` call, and restart the App.

6. After HTTP readiness, prepare `sec-core` through deployment and attach by
   PID:

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID
```

7. Verify that `aw connect` prints `completed`.

### QwenPaw plugin runtime behavior

- **Event boundaries**:
  - With `session.start` enabled, the first native `on_reply` per
    `agent.state.session_id` opens a Scope and reports start before model
    dispatch, including tool-free replies.
  - With `input.submit` enabled, every reply waits for Ready and its Scope
    before model dispatch. Adding `input.submit` to a deployment started without
    it requires draining and restarting the App before reattaching.
  - With only `tool.before` and/or `tool.after`, model calls can overlap
    attachment preparation; the first tool waits for Ready and fixes the Scope.
    Tool-only replies without tools create no remote Scope.
- **Configured vs. direct middleware**: `QwenPawPlugin.from_config` runs with
  `required` availability, 5000 ms default attach timeout, native before
  blocking, and after result replacement or withholding. After a missed deadline
  or disconnect, a request without a policy can still produce text if no input
  gate applies, while its tools fail locally; a request that already holds a
  policy keeps unrelated tools working and withholds unchecked protected
  results; new requests recover automatically via the background controller.
  Direct `QwenPawPlugin(instance)` supports optional `native_fallback` and
  per-reply Tasks, but rejects result replacement routes because public
  middleware cannot guard all native delivery channels.

### Use the optional AgentSight v3 writer in QwenPaw

The candidate requires Linux x86-64 and matching core and QwenPaw adapter
wheels. The host must own reply dispatch and the session keys. For the
16-byte registry table, use [the registry procedure](#attribute-native-tool-threads).

1. Before startup, register one carrier with the QwenPaw plugin. Use your
   AW `instance` and the native plugin `api`. The configuration factory
   `QwenPawPlugin.from_config` also accepts `tid_carrier`.

```python
from aw_sdk_qwenpaw import QwenPawPlugin
from aw_sdk_qwenpaw.sight import SightCarrier

carrier = SightCarrier()
plugin = QwenPawPlugin(instance, tid_carrier=carrier)
plugin.register(api)
```

2. After registration, [map the v3 table](native-sdk.md#publish-an-agentsight-v3-digest).
   Attach the resulting `writer` once. Wait for the matching policy before
   dispatch. The trusted host supplies the original key for this session
   lifetime and the expected native session ID. Implement `consume_reply`
   to start, consume and close one reply inside the context.

```python
carrier.attach(writer)

async def dispatch(native_id, session_key):
    with carrier.request(native_id, session_key):
        await consume_reply()
```

3. Check that each tool step publishes the expected digest on the executing
   thread. A mismatched ID or missing active AW Scope blocks tool entry.
   The carrier restores the previous marker at suspension, return or failure.
   If a suspended coroutine loses its Scope, the carrier unwinds it under
   the original key. If the Scope expires between chunks, the carrier
   closes the stream under the same key. Its `finally` block can await
   cleanup. New calls and each subsequent pull require a valid Scope.
   Let cancellation and other termination signals propagate after cleanup.
   The carrier preserves child failures in an `asyncio.TaskGroup`.
   It covers wrapped tool bodies, child Tasks and work submitted via
   `asyncio.to_thread` and `loop.run_in_executor`.
4. For a synchronous callback or direct thread pool submission, call
   `capture` inside the tool. Supply your event loop, pool and callbacks.
   Wait for both callbacks before the tool returns. Independent submissions
   without this wrapper have no automatic attribution.

```python
loop.call_soon(carrier.capture(complete), result)
job = pool.submit(carrier.capture(read_file), path)
data = await asyncio.wrap_future(job)
```

Drain all work before plugin shutdown. Shutdown closes the writer. Retire
the worker on restore failure or replacement of the AW instance. Restart
without the carrier to disable this integration. Verify access decisions
separately with the policy service.

### Attribute native tool threads

Enable the
[sec-core session registry](../providers/sec-core.md#bind-linux-tool-sessions)
and run the trusted Linux process in the host PID namespace for a host-ID
consumer. For delegated maps, follow the [descriptor ownership and local PID
requirements](../providers/sec-core.md#attribute-custom-sdk-tools).

> [!IMPORTANT]
> - `AW_TID_CARRIER_MAP` must point to a writable, initially zeroed
>   `BPF_F_MMAPABLE` array (1024 entries, 4-byte keys, 16-byte values), or for
>   userspace inspection `file:/run/aw-agent/threads.bin` (a new zero-filled
>   16384-byte mode-`0600` file owned by the application). Kernel enforcement
>   requires a BPF consumer with session policies and fork inheritance.
> - `TidCarrier` requires lock-free 64-bit atomics from Linux `libatomic.so.1`.
> - Drain all requests, child Tasks, worker pool jobs, and async tool streams
>   (via `aclose()`) before closing the carrier or shutting down the plugin.
>   After a producer crash, drain inherited tasks and replace the shared table
>   before starting a new producer.

1. Export the map and registry paths before constructing the shipped QwenPaw
   plugin (this enables `EPERM` translation to
   `AwError("tid_carrier_policy_denied")`):

```bash
export AW_TID_CARRIER_MAP=/sys/fs/bpf/aw/tid_sessions
export AW_TID_SESSION_REGISTRY=/run/aw-agent/sessions.json
```

   Alternatively, pass `tid_carrier=carrier` directly to `QwenPawPlugin(instance)`,
   `QwenPawPlugin.from_config(...)`, or `AfterOnlyPlugin(...)`. After-only
   deployments require an external lifecycle owner to publish the session before
   tool dispatch.

2. For direct Python SDK callers borrowing a writable descriptor:

```python
from aw_sdk.tid_carrier import SessionSlotResolver, TidCarrier

carrier = TidCarrier.from_fd(fd, SessionSlotResolver(registry_path), translate_eperm=True)
tool = carrier.wrap(tool_function)
try:
    carrier.install_executor()  # Call on the application's asyncio loop.
    with carrier.request(session_id):
        result = await tool(**arguments)  # An async tool in this example.
finally:
    carrier.close()  # After all tool streams and submitted work have drained.
```

#### Thread-attribution guarantees and failure codes

- **Session binding receipts**: In the lifecycle-owning plugin, concurrent
  replies for a session wait for one start on the current SDK registration. Each
  dispatch verifies the active row against the Scope's instance ID, binding
  epoch, target, and workspace. After an uncertain callback, the plugin checks
  whether that step created a pending or active reservation for the exact Scope
  and binding epoch so a later reply on the same registration can retry; without
  a receipt, the session stays fenced with `tid_carrier_session_step_uncertain`.
  Concurrent replies share Scope release; cancelling one waiter keeps the
  receipt and release intact; a new registration cannot adopt an old binding.
- **Execution wrapping and streams**: QwenPaw wraps the effective registered
  tool body or verified MCP Driver execution leaf (including instance overrides
  and later decorators), keeping native governance and Driver approvals at
  Harness identity. Every synchronous call, coroutine resume, generator pull,
  and finalizer restores the previous thread state on return so framework code
  between pulls sees zero. Each async stream resumes and finalizes on one
  asyncio Task. Leaving a tool or reply, or closing the public Toolkit iterator,
  closes remaining inner streams under their captured slots with a 60-second
  event-loop deadline; on timeout, the caller gets `tid_carrier_cleanup_timeout`,
  later dispatches fail with `tid_carrier_cleanup_fenced`, and the mapping stays
  owned until cleanup finishes. Live TID collisions also block tool entry.
- **Child tasks, executors, and fork**: `install_executor()` propagates the slot
  to child asyncio Tasks (without leaking AW ContextVars across suspension
  points on a shared `contextvars.Context`) and to `asyncio.to_thread` /
  `run_in_executor` jobs, while Harness-created Tasks keep Harness identity.
  Independently scheduled callbacks (including C-extension callbacks) need their
  own boundary. If the application replaces either loop hook, installation
  raises `tid_carrier_executor_in_use`. Forked children inherit attribution in
  the kernel; Python maps the table with `MADV_DONTFORK` and rejects child-side
  access.

## Async lifecycle and availability

| Call | Purpose |
| --- | --- |
| `await instance.connect()` | Runs one connection attempt. |
| `instance.start()` | Starts one background reconnect loop (`state` and `last_error` report status). |
| `await instance.stop()` | Stops reconnection, pauses background retries and waits for the current release. Pending releases stay queued. Call `instance.start()` or `instance.listen()` to resume retries. |
| `await instance.retry_release()` | Retries up to four queued releases. The batch stops at the first failure. You can call this method while background retries are paused. |
| `await instance.close()` | Stops background work and attempts to release all remaining tasks and the registration. The application and shared Service keep running. |
| `await instance.task()` / `await task.invoke_native(hook, payload)` | Opens a Task and invokes a native route, returning `(code, stdout_bytes, stderr_bytes)`. Always close in `finally` or `async with`. |

- **Availability and timeouts**: Modes and policy rules match the
  [TypeScript SDK](native-sdk.md#availability-and-task-ownership).
  Use `native_fallback` only if the target has no
  [required events](../configuration.md#document-fields). If the transport is
  unavailable, active tasks stay in fallback after one bounded check.
  Recovery applies to new tasks. `required` transport loss
  retires the connection and fails existing tasks while background reconnection
  prepares new tasks. Lifecycle RPCs default to 1000 ms. `LanguageSource.create()`
  allows 5000 ms each for registration (`register_sdk`) and opening a task
  Scope (`open_scope`). The Service discovers Providers during both operations.
  An explicit `timeout_ms` applies to all lifecycle RPCs.
  Callback RPCs allow at least the event budget plus 1000 ms for transport.
  AW never replays callbacks or tools if their outcome is unknown.
- **Errors, cancellation, and cleanup**: `asyncio.CancelledError` stays
  cancellation. Configuration, protocol, and Provider errors plus explicit
  denials never become transport fallback. Before-denial prevents tool entry;
  post-processing errors propagate through the native task (public middleware
  does not include resident Coordinator streaming withholding or managed
  MCP/credential seams, and middleware that alters inputs after AW is outside
  the final-input guarantee). While the Service is reachable, failed or
  cancelled callbacks drain their event before propagating the exception. If
  native code stops between steps, call
  `await task.close_event(hook, original_payload)` before another event on the
  same Task. Close Tasks only after native generators drain.
- **Scope lease monitor**: Native Sources using `required` availability and the
  invocation ledger can call `await task.watch_scope(probe=..., on_failure=...)`
  after activation to renew the Service lease during waits, latch bridge
  failures, and stop cleanly when the Task closes. The configured QwenPaw plugin
  uses this capability.

### Share a tool between native and Python callbacks

When both callbacks see the same tool, let the Service choose one owner for
each phase. Use matching SDK and Service builds with a fixed, required
`sdk/application` registration.
Use explicit calls for these tools. In this mode, `wrap_tool` (including
streams) and `instrument` with tool methods raise `sdk_tool_sources_unsupported`
before installing a wrapper, even when the policy checks only results.
Input-only instrumentation remains available. Keep automatic tool wrapping,
reloadable sessions and optional fallback on the single-source path.

Use a target without instrumentation profiles. The declaration describes
capabilities. The application installs and verifies the actual callbacks.
After admission, the SDK skips a tool phase locally when no step selects
the tool. An implicit observer still requires a callback. If both phases
are empty, a single-source wrapper passes the original arguments through.

For a local skip, `before_tool` and `after_tool` report `coverage="checked"`
when the phase has a Hook and the caller owns that phase. The SDK checked
the tool selector locally. An absent phase or an unassigned caller gets
`coverage="not_configured"`. If a step matches, the SDK rejects a missing
or incorrect source ID before dispatch.

This example models a native input check around a Python wrapper. Both
phases are configured. Native code can block, and only Python can adopt input
changes or filter the result. Pass your Service endpoint to `connect_tools`.
Inside `async with connect_tools(endpoint) as source` and
`async with source.session() as session`, call `await invoke(session, run, data, call_id)`
with the async tool, its input dictionary and a unique call ID.

```python
from aw_sdk.sources import LanguageSource


def connect_tools(endpoint):
    return LanguageSource.create(
        endpoint=endpoint, target="app", availability="required",
        replace_input=True, replace_result=True, withhold_result=True,
        native_tool_hooks={
            "tool.before": {
                "mode": "control", "effects": ["observe", "block"], "failure_actions": [],
            },
        },
    )


async def invoke(session, run, data, call_id):
    owners = session.tool_owners

    async def wrapped(args):
        if owners["tool.before"] == "python":
            _, args, _ = await session.before_tool(
                "run", args, call_id=call_id, tool_source="python"
            )
        result = await run(args)
        reply = await session.after_tool(
            "run", args, result, call_id=call_id, tool_source="python"
        )
        return reply.get("replaced_result", result)

    if owners["tool.before"] == "native":
        _, data, _ = await session.before_tool(
            "run", data, call_id=call_id, tool_source="native"
        )
    return await wrapped(data)
```

Read `session.tool_owners` on entry, or after `await session.prepare()` outside
a context manager. The mapping is read-only. A blocking check selects
`native` here. An input rewrite selects `python` for the entire before phase.
Only Python declares the after phase. Pass each callback's own fixed ID and
carry the same call ID and effective input across phases. Propagate every
denial or failure without retrying the tool. Missing assignments prevent
session entry, and a missing or wrong callback ID prevents dispatch.

To restore single-source use, drain and close the source, remove
`native_tool_hooks` and `tool_source`, then reconnect with one callback path.

## Cooperative control

1. Install native callbacks first, then call `instance.listen(automatic=False)`
   to publish an initially detached listener (or `automatic=True` for automatic
   attachment plus CLI control).
2. For QwenPaw, `QwenPawPlugin` defaults to explicit attachment; pass
   `QwenPawPlugin(instance, automatic=True)` to connect and reconnect in the
   background. Read `application_id` for the discovery ID.
3. Use `aw instance list`, `aw connect`, and `aw disconnect` following the
   commands, deadlines, and restart rules in
   [cooperative control](native-sdk.md#cooperative-attach-and-detach).
4. Call `await instance.stop()` to withdraw the listener and
   `await instance.close()` to release resources.

## Deferred tool-after attachment

Use the experimental `AfterOnlyPlugin` when `qwenpaw app` must start
independently of AW and `sec-core` and enforce `tool.after` policy only.

> [!IMPORTANT]
> Use `plugins.aw-after` alone (it replaces `plugins.aw-sdk`). This plugin
> accepts `tool.after` policy only and rejects `input.submit` and configured
> `tool.before` checks.

1. Copy `share/anolisa-aw-sdk-qwenpaw/examples/qwenpaw-after/` from the
   installed `anolisa-aw-sdk-qwenpaw` wheel into a new native plugin directory
   and enable `plugins.aw-after`.
2. Export `AW_SOCKET` to the private socket selected by your AW configuration,
   and start `qwenpaw app` normally.
3. After HTTP readiness, start or prewarm `sec-core` via its deployment
   entrypoint, then attach from a second terminal using the application PID:

```bash
aw connect --config /absolute/aw.yaml --sdk-pid APPLICATION_PID \
  --timeout-ms 10000
```

   With `daemon.startup: on_demand`, `--sdk-pid` starts or reuses AW, waits for
   the listener, and confirms Ready for that exact PID/start identity (if the
   process hosts multiple SDK instances, use `--sdk-instance`). Supplying
   `--socket` connects only to an existing Service. The CLI never launches the
   Agent or `sec-core`.

4. Verify that `aw connect` prints `completed`.

### Deferred attachment behavior and teardown

- **Lazy Scope admission**: Prompts can enter the model before attachment, and
  tool-free replies can finish without AW. At the first tool, the boundary waits
  up to `attach_timeout_ms` (default 5000 ms, range 100–60000) for Ready, opens
  a Scope with an after-only snapshot, and reuses the resident invocation
  ledger, Coordinator withholding, and reviewed publication. An internal
  `tool.before` observation route correlates calls without running a before
  scan.
- **Failure semantics**: Availability is fixed to `required`. A timeout refuses
  tool dispatch; scanner errors withhold unchecked output while keeping the HTTP
  process alive; uncertain cleanup keeps the resident failure fence. There is no
  task fallback or tool replay. `reconnect_ms` defaults to 100 ms for discovery
  polling. Each reply passes its native workspace and clean Hook environment;
  direct Python callers can also pass `cwd` and `environment` to
  `instance.task(...)`.
- **Stop and remove**: Let active work drain, detach the SDK instance, and stop
  AW and `sec-core` via their own lifecycles. To remove this boundary, disable
  `plugins.aw-after` and restart `qwenpaw app` (disabling the plugin removes the
  extra protection; `aw run` is unchanged).
- **Acceptance baseline**: Verified on QwenPaw `2.2.2.post1` and AgentScope
  `2.0.10` with the pinned `after-only-sdk` suite. Measure plugin startup delta,
  backend preparation, and first-tool wait separately in your environment.

## Verified coverage

The default gate builds and installs wheels outside the repository, verifies
framework-free imports, and runs shared lifecycle, transport, and cooperative
control tests. Real-App acceptance used QwenPaw `2.2.2.post1` / AgentScope
`2.0.10` with a controlled model and native observer plugin, verifying absent
and online Service, loss, recovery, explicit AW denial, public native events,
and exactly-once shell side effects. Other versions negotiate capabilities and
need version-specific acceptance.

Native Skill, input/result rewriting, background offload, and managed MCP
combinations require separate acceptance before rollout. See the
[QwenPaw guide](../agents/qwenpaw.md) for the full managed entrypoint.

## Hermes Gateway workers

A dedicated in-process Hermes `0.23.1` Gateway can start its own API and attach
to AW by PID.

Prerequisites:

- Install the matching `anolisa-aw-sdk` wheel in the worker venv.
- Set the `hermes` target's `argv` to `[/opt/hermes-agent/hermes, chat, --cli]`
  and run AW under the worker's Linux user.
- For a frozen deployment, keep the complete official source tree at revision
  `3b421578588243f920886e6fe79a6faa87ea026e` separate from the dependency-only
  venv built with `uv sync --frozen --no-install-project`. AW verifies source
  contents, executable bits, and permissions even without Git.
- Before starting Python, use a read-only bytecode-free source tree with
  `PYTHONDONTWRITEBYTECODE=1`, or set `PYTHONPYCACHEPREFIX` to a new empty
  mode-`0700` directory owned by the worker user.
- Disable Gateway profile multiplexing.

1. Install the native plugin into the worker profile once and compile the
   Descriptor from the exact configuration the controller will use:

```bash
umask 077
export AW_HERMES_PYTHON=/opt/hermes-venv/bin/python
aw connect --config /srv/hermes/aw.yaml --agent hermes --native-profile /srv/hermes/profile
aw config descriptor --config /srv/hermes/aw.yaml --agent hermes \
  --profile hermes-installed-native-hooks > /srv/hermes/descriptor.json
```

2. In the Hermes profile, configure `plugins.hook_callback_timeout`:
   - If `session.start` is enabled, set `plugins.hook_callback_timeout: 0` before
     attaching so Hermes `0.23.1` executes each callback on its calling thread
     and overlapping session starts all reach AW.
   - For tool-only configs with `tool.before`, set
     `plugins.hook_callback_timeout` to at least the AW event budget plus 5
     seconds for cleanup (or `0` for unlimited).
3. Start the worker with `HERMES_HOME=/srv/hermes/profile`, `aw-native-hooks`
   enabled, and the verified source on `PYTHONPATH`. In the Gateway's async
   entrypoint, install the listener before starting the API, and drain active
   turns before calling `control.close()` (install once per worker process;
   start a new worker to listen again after `close()`):

```python
from aw_sdk.hermes import listen
from gateway.run_api import start_gateway_api, stop_gateway_api

control = listen(runner, config_file="/srv/hermes/aw.yaml",
                 descriptor_file="/srv/hermes/descriptor.json", attach_timeout_ms=15000)
api = await start_gateway_api(runner)
try:
    await shutdown_requested.wait()
finally:
    await stop_gateway_api(api)
    await control.close()
```

4. Under the same Linux user, attach to the Python PID running the Gateway loop:

```bash
aw connect --config /srv/hermes/aw.yaml --sdk-pid "$WORKER_PID" --timeout-ms 30000
```

5. Verify that `aw connect` returns `completed`.

### Hermes Gateway event behavior

- **Lifecycle events**: The first protected `on_session_start` per session ID
  opens the turn's AW Task in the session workspace (even on tool-free turns)
  and is remembered for the attachment lifetime, so prompt rebuilds after a
  model switch keep the original start. With a tool-only policy, the first tool
  opens the Task and tool-free turns open none. Subscribed `turn.stop` can open
  the Task at turn completion; subscribed `session.end` uses the recorded
  workspace at finalization even if the first turn was interrupted.
- **Tool hooks and failures**: This profile supports `observe` and `block`
  before tools, plus `observe` and `replace_result` after tools. A missed attach
  deadline blocks tool dispatch for that turn; later unavailable turns reject
  tools immediately without repeating the startup wait while the model can still
  reply. With `on_error: withhold_result`, a failed result check writes
  `AW result withheld` to model-bound history (already-executed tool side
  effects remain). Result-only automatic metadata collection preserves native
  argument rewrites. Release errors stay on the drained Task. Regenerate the
  Descriptor after any configuration change.
