# Deploy resident SDK applications

[中文版](../../../zh/aw/deployment/resident.md)

Use this guide to run long-running Claude, Pi, Qoder SDK, and QwenPaw hosts
under `aw run` with task factories, managed MCP servers, and clean shutdown.

## Resident Pi and Claude SDK hosts

Prerequisites before starting:

- Install matching AW, Provider, and pinned SDK packages in the deployment image.
- Start the `sec-core` daemon separately and supply a real custom Hook executable
  if your policy uses custom Hooks.
- Replace all example paths in the
  [shared configuration example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.resident-sdk.yaml).

1. Launch the resident target with `aw run`:

```bash
aw run --config /etc/aw/aw.yaml --agent claude
aw run --config /etc/aw/aw.yaml --agent pi
```

### Wire a resident Claude host

1. Set the `claude` target's `argv` to the application's Python interpreter
   followed by `-m aw_claude -- -m application` (for foreground Gunicorn, use
   `-m aw_claude -- -m gunicorn -c conf/gunicorn.py main:app`, and create task
   clients inside worker processes after fork).
2. Create one client per sequential conversation through `aw_claude.create_client`,
   and keep `disconnect()` in `finally` so unfinished queries receive an
   interrupt:

```python
from aw_claude import create_client

client = create_client(options)
try:
    await client.connect()
    await client.query(prompt)
    async for message in client.receive_response():
        yield message
finally:
    await client.disconnect()
```

3. For in-process MCP tools, import `create_sdk_mcp_server` from `aw_claude` and
   create a fresh server for each client while keeping your SDK `tool`
   definitions and closures. See the
   [managed MCP contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/adapters/claude-mcp.md)
   for single-text replacement, error handling, and correlation rules.

Claude client rules:

- **Sequential vs. concurrent queries**: Reuse a client only after its response
  and callbacks drain (conversation state and resume/session-store options stay
  intact). Run concurrent work on separate clients with independent `cwd` and
  `env`.
- **Single-message input**: Each `query()` accepts a string or a finite
  single-message `AsyncIterable`; multi-message input fails before dispatch.
  Send follow-up turns as sequential queries.
- **Drain before result**: Both `receive_response()` and `receive_messages()`
  drain callbacks before yielding `ResultMessage`; EOF without `ResultMessage`
  raises an error.
- **`tool.after` fault recovery (`on_error: report`)**: AW recovers only from
  completed Provider nonzero exits, incomplete input, Provider error replies,
  protocol errors, and verified `failure_detail: deadline_exceeded` transport
  deadlines—and only when the Task Scope and invocation identity are valid, the
  failure audit completed, no effects were returned, and the terminal failure
  action is `report`. Original results then reach the next model turn for native
  HTTP MCP text/`structuredContent` and built-in tools like Bash, and the client
  stays usable. Identity/Scope faults, cancellation, cleanup errors, invalid
  native responses, unknown transport details, and audit failures remain
  fail-stop. Unconfirmed pre-tool checks deny the call; managed SDK MCP converts
  invalid handler results to tool errors before `tool.after`. Post checks cannot
  undo executed side effects.
- **Client shutdown**: During `disconnect()`, AW still tries to stop the SDK
  subprocess and drain callbacks if the interrupt fails. If native work cannot
  drain, AW terminates the foreground group managed by `aw run`. Configure the
  supervisor to restart that group.
  With [native startup or cooperative attach](../agents/claude-sdk.md),
  AW reports the error and retires only the affected client. The host group stays alive.
  After native work drains, AW logs unconfirmed session or Scope cleanup
  to stderr and preserves the disconnect result.
- **Planned shutdown**: Drain active requests before sending a termination signal.
  Set `shutdown_grace_ms` on the target to allow time for cleanup. The default
  [shutdown grace](lifecycle.md) is 2 seconds after the first forwarded signal.

### Wire a resident Pi host

1. Export `createSession` and `runWorker` from your Pi module, install business
   callbacks before returning from `createSession`, and close each session on
   completion:

```javascript
export async function createSession({ sdk, cwd }) {
  return sdk.createAgentSession({ cwd /* application model/tools/options */ });
}
export async function runWorker({ withSession }) {
  await serveRequests(async (request) => {
    return withSession({ cwd: request.workspace, environment: request.environment },
      async (session) => session.prompt(request.prompt));
  });
}
```

   Concurrent prompts on one session are rejected. Route all SDK client creation
   through this factory instead of creating unmanaged clients elsewhere.

### Evidence and boundary notes

- Optional evidence belongs to each acknowledged Task Scope, drains when that
  Scope closes, and stays isolated across parallel tasks. Native callback
  metadata from configured Hooks is recorded even when source identity is
  unverified. An empty policy adds no tool callbacks, and startup integration
  adds no verified AgentSight association. Set evidence `mode: off` to disable
  source I/O.
- Opaque MCP tools require explicit security semantics. Schema, BeforeModel, and
  Retrieve capabilities follow the admission requirements in the
  [resident contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/adapters/resident-sdk.md).

## Use one security policy for resident SDKs

You can apply the
[shared SDK security example](../../../../../src/aw/crates/aw-service/examples/aw.sdk-security.yaml)
to either Qoder SDK or QwenPaw via `--agent`.

1. Replace every absolute path in `aw.sdk-security.yaml`, initialize the native
   runtime for your target, and start `sec-core` on the configured socket.
2. Validate the configuration and verify `configuration valid` before launching:

```bash
aw config validate --config /absolute/path/aw.sdk-security.yaml
aw run --config /absolute/path/aw.sdk-security.yaml --agent qoder-sdk -- "your prompt"
QWENPAW_WORKING_DIR=/absolute/qwenpaw-home aw run \
  --config /absolute/path/aw.sdk-security.yaml --agent qwenpaw
```

Policy behavior in this shared setup:

- **Target projection**: The `sec-core` step matches only
  `native:qoder-sdk:Bash` and `native:qwenpaw:execute_shell_command`. AW
  projects steps for the chosen `--agent` before capability admission and
  Provider preparation. Other tools still run the custom before/after checks
  without acquiring an implicit `sec-core` scan; add explicit selectors and
  Provider tool mappings to widen coverage.
- **Boolean Hook contract**: Custom scripts read one normalized event from
  `stdin` and print a JSON boolean with exit code `0`. Before `true` requests
  `block`; after `true` records `observe`; after `false` produces no effect and
  still succeeds. To withhold delivery on a failed result check, exit nonzero so
  `on_error: withhold_result` stops delivery and further dispatch.
- **Operations and credentials**: Native permissions and the caller's daemon or
  App lifecycle remain active. Apply policy updates only while idle between
  closed Queries or completed replies. For private credentials, wire the
  [explicit execution factory](../../../../../src/aw/docs/design/en/adapters/private-execution.md)
  in application code; this YAML configures security policy only.
