# Claude SDK

[中文版](../../../zh/aw/agents/claude-sdk.md)

Use this guide to integrate Claude Agent SDK (Python `0.2.88` / bundled CLI
`2.1.161` verified baseline, Python `0.2.182` / CLI `2.1.325`, or TypeScript
`0.3.325` / CLI `2.1.325`) with AW. Build AW with the
[integration tutorial](../integration.md) first, and run source examples from
`src/aw`.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed foreground worker | `aw run --agent claude` + `aw_claude.create_client` | Single client per worker; `input.submit`, `tool.before`, `tool.after`, `compact.before`, conditional `security.violation` |
| Native startup + idle updates | `aw instance prepare` + `aw_resident.prepare_native` | Own process group (`setsid`); `aw update` between disconnected clients |
| Cooperative resident Python worker | `anolisa-aw-sdk-claude` (`ResidentClaude.from_config`) + `aw connect --sdk-pid` | Multiple clients, managed MCP, `replace_input`, `replace_result`, `input.submit`, or single-use Bash approvals (`claude-resident-approvals`) |
| TypeScript foreground Query | `aw run --agent claude` + `AW_CLAUDE_SDK_BRIDGE` (`createQuery`) | Single foreground Query; `tool.before` (`observe`/`block`), `tool.after` (`observe`), conditional `security.violation` |

## Start a Claude SDK worker

Prerequisites:

- Use a Python environment with Claude Agent SDK `0.2.88` (bundled CLI
  `2.1.161`; the pinned requirements file avoids a reproduced MCP 2.x
  incompatibility). Keep model credentials in SDK settings.
- Keep `options.cwd` equal to the launch `cwd`. Do not override `cli_path`, do
  not detach, and do not start multiple clients in one direct task-worker
  binding (use the [resident entrypoint](../deployment/resident.md) for multiple
  clients).
- Keep every Claude SDK event budget within `1..55,000 ms` (`aw run` enforces
  this after static validation).

1. Prepare the Python virtual environment from `src/aw`:

```bash
python3 -m venv target/claude-sdk-venv
target/claude-sdk-venv/bin/pip install -r tests/claude-sdk-requirements.txt
```

2. Copy `crates/aw-service/examples/aw.claude-sdk.yaml`, set the Agent `argv`
   interpreter to the absolute `target/claude-sdk-venv/bin/python` path, and
   create the client through `aw_claude.create_client(options)` (AW injects
   `aw_claude` on `PYTHONPATH` for the launched worker):

```python
from aw_claude import create_client

async with create_client(options) as client:
    await client.query(prompt)
    async for message in client.receive_response():
        handle_message(message)
```

3. Run the worker and check status:

```bash
target/debug/aw run --config /absolute/aw.claude-sdk.yaml --agent claude -- 'Use echo to return hello.'
target/debug/aw service status --config /absolute/aw.claude-sdk.yaml
target/debug/aw service stop --config /absolute/aw.claude-sdk.yaml
```

4. Verify readiness (published after the real SDK initialization handshake
   accepts callbacks).

### Worker Hook, settings, and compaction rules

- **Tool Hook boundaries**: AW observes or denies `PreToolUse`; `PostToolUse`
  and `PostToolUseFailure` (including MCP `is_error` / `isError` and Bash
  failures) supply `tool.after` observations. Denied tools never emit a
  synthetic after event. Existing Hook vetoes and native permissions stay
  active. Python SDK pre-hook `updatedInput` and wrapped permission
  `updated_input` modifications are denied.
- **Competing `PreToolUse` and permission hooks**: Under an explicit `enforce`
  before policy, AW runs the Provider check and denies any guarded tool also
  matched by a native settings `PreToolUse` matcher (including logging-only
  hooks, indeterminate matchers, or unreadable settings) because the CLI runs
  them concurrently without exposing merged arguments. When `tool.before` is
  active, nonempty `PermissionRequest` matchers and caller-supplied
  `permission_prompt_tool_name` fail before initialization (use `PreToolUse` or
  wrapped `can_use_tool` instead).
- **Native settings and relay**: The factory preserves `setting_sources`,
  `settings`, `plugins`, and SDK/HTTP/stdio `mcp_servers` in native order
  (`extra_args` allows only `strict-mcp-config: None`). Resident clients resolve
  CLI effective settings before accepting queries and snapshot upstream model
  endpoint, proxy, and TLS settings at `connect()` (create a new client to pick
  up changes; native credentials remain with the CLI; requires SDK `0.2.88` /
  CLI `2.1.161` settings-control interface). Required output
  `on_error: withhold_result` is unsupported on the plain foreground worker and
  fails before startup. `sec-core` `check_skill` is not yet verified for Claude.
  See the
  [Adapter contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/adapters/claude-sdk-adapter.md)
  and [sec-core guide](../providers/sec-core.md).
- **Compaction observation (`compact.before`)**: Python factories and resident
  workers observe native `PreCompact` (`manual` or `automatic`), sharing one
  operation ID across steps and reusing any active turn ID. AW omits
  instructions and transcript paths, returns an empty Hook response even on
  observation failure, and preserves native callbacks and ordering. TypeScript
  workers do not expose this event.
- **CLI restrictions**: `aw connect` does not provide persistent installation
  for `claude-sdk`, and all `--native-*` overrides are unsupported.

### Final tool-result security boundary

Because an application `PostToolUse` callback can still return
`updatedToolOutput` after `tool.after`, configure a required `security.violation`
policy (`on_error: block`) to enforce a final check inside the bundled CLI right
before HTTP transmission of the serialized Anthropic Messages request.

Prerequisites:

- Exact fingerprinted builds on Linux `arm64` or `x86_64`: Python SDK `0.2.88` /
  CLI `2.1.161`, Python SDK `0.2.182` / CLI `2.1.325`, or TypeScript SDK
  `0.3.325` / CLI `2.1.325`. Unknown builds fail required admission.
- Fresh foreground `create_client` with `setting_sources=[]`, no `settings`,
  `plugins`, `resume`, custom agents, or runtime/provider overrides; direct
  Anthropic-compatible HTTP(S) base URL (gateway prefixes like `/apps/anthropic`
  are supported); explicit model ID (no fallback; aliases `auto`, `default`,
  `sonnet`, `opus`, `haiku` are rejected); `tools=["Bash"]` or `tools=[]`; and
  in-process SDK MCP servers only. Background execution is disabled.

Behavior:

- AW installs a private Bun preload covering global `fetch` and pooled
  `FetchSession.fetch` (omitted on ordinary Post-only launches). It binds final
  text to session, call, tool name, and input, invokes AW Hooks, and sends an
  immutable checked body. Requests with bodies on other routes (including token
  refresh or other model APIs), application Hook context injection, and
  unsupported envelopes fail before sending.
- Denial, policy error, timeout, missing identity, or changed historical results
  withhold the tool content (already-executed tool side effects remain). Final
  receipts store only digests and a withholding flag. Early denial, error, or
  cancellation closes the AW event with a bounded cleanup call.
- Resident sessions, subagents, alternative model APIs, and multimodal delivery
  are outside this certified scope. Opt-in acceptance on Python SDK `0.2.182`
  also verified Alibaba Cloud Token Plan (`qwen3.8-flash`) through a capture
  proxy forwarding exact checked bytes.

### TypeScript foreground Query

Prerequisites: Linux, Node.js 22+, `@anthropic-ai/claude-agent-sdk@0.3.325`, and
a `claude-sdk` target with `argv: ["/absolute/path/to/node", "/absolute/path/to/worker.mjs"]`.
Unknown TypeScript SDK fingerprints fail even for Post-only launches.

```javascript
const { createQuery } = await import(process.env.AW_CLAUDE_SDK_BRIDGE);
const query = await createQuery({
  prompt: "Run printf hello once and report its result.",
  options: {
    model: "claude-sonnet-4-6", settingSources: [],
    tools: ["Bash"], allowedTools: ["Bash"], maxTurns: 2,
  },
});
try {
  for await (const message of query) console.log(JSON.stringify(message));
} finally {
  query.close();
}
```

This entrypoint supports one foreground Query, `tool.before` (`observe`/`block`),
`tool.after` (`observe`), and the conditional final check (`cwd`, `env`, public
SDK `mcpServers`, and native tool `hooks` run after AW). Input replacement,
result compression, resident reload, native command steps, and runtime
reconfiguration are unavailable in this profile.

### Enable Bash PreTool and PostTool optimization

1. Copy the
   [shared Tokenless configuration](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml),
   select the `claude` target, and replace all absolute executable, worker, and
   state paths. Keep your application's native permission policy. See the
   [Tokenless guide](../../../../user-guide/en/aw/tokenless.md).
2. Place completion observers and custom steps before any trailing
   `replace_result` steps so they inspect the original result.

Runtime rules:

- PreTool denies the original Bash call and returns retry arguments so the retry
  passes all policies and native permissions again.
- PostTool replaces only completed, non-image, non-interrupted Bash `stdout`
  (preserving `stderr` and other fields; failure with `report` keeps original
  output). Native HTTP MCP tools project serialized `structuredContent` or a
  single text block (multi-block and media results stay unchanged); use the
  [managed MCP factory](../deployment/resident.md) for reliable MCP business
  error classification. Run pinned native tests via
  [contributing](../../../../../src/aw/CONTRIBUTING.md).

## Native startup and idle policy updates

> [!IMPORTANT]
> Start the dedicated host in its own process group with `setsid python native_host.py`.
> AW rejects hosts without their own process group before readiness.
> With `prepare_native()`, the application owns the group. If an interrupt or
> callback drain fails, AW withholds the unconfirmed result and reports the
> error. Disconnect the affected client. The host and other clients can continue.
> AW still tries to stop the CLI and drain callbacks during disconnect.
> If native work cannot drain, the task reservation can block idle policy updates.
> After native work drains, AW logs unconfirmed Scope cleanup and preserves the native result.

1. Add one-time AW preparation to your Python host, keep `aw_claude.create_client`
   for every client, close every client, and release the binding in `finally`:

```python
import asyncio
import json
import os
import subprocess
import sys

prepared = json.loads(subprocess.check_output(
    ["aw", "instance", "prepare", "--agent", "claude"], text=True))
os.environ.update(prepared["environment"])
sys.path[:0] = prepared["environment"]["PYTHONPATH"].split(os.pathsep)

from aw_resident import prepare_native

async def main():
    await prepare_native()
    from application import run_worker
    await run_worker()

try:
    asyncio.run(main())
finally:
    subprocess.run(["aw", "instance", "release", "--binding", prepared["binding"]],
                   check=True)
```

2. Once ready and all clients have disconnected and finished cleanup, run
   `aw update --agent claude`. Open clients keep their policy until disconnect;
   new clients fetch the updated routes before SDK connect.

## Cooperative attach for a native Python worker

Prerequisites:

- Install `anolisa-aw-sdk`, `anolisa-aw-sdk-claude`, and Claude Agent SDK
  `0.2.88` in the worker's Python environment (legacy `aw_sdk.claude` forwards
  to `aw_sdk_claude` when installed), running under the same Linux user as AW.
- Start standalone workers with `setsid python worker.py`. In Gunicorn, call
  `os.setsid()` in `post_fork` and create `ResidentClaude` inside each worker
  after fork. Factory creation requires a private session. If native work cannot
  drain during disconnect, `ResidentClaude` closes the affected client and reports
  the error. Cooperative cleanup never terminates the host process group.
- This entrypoint always requires AW (no `native_fallback`).

1. Compile the `claude-resident-hooks` Descriptor at deployment (if
   `allow_plaintext_http_hosts` is nonempty, all write bits MUST be cleared, for
   example mode `0400`):

```bash
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /absolute/aw.yaml --agent claude \
    --profile claude-resident-hooks > "$staged"
  install -m 0400 "$staged" /absolute/aw-claude.descriptor.json
)
```

   Omitting `descriptor_file` falls back to offline `aw config show` parsing.

2. Start the listener on the worker event loop (`listen()` for explicit attach,
   or `listen(automatic=True)` for automatic attach). Each client waits up to
   `attach_timeout_ms` (default 5000 ms) at `connect()`:

```python
from aw_sdk_claude import ResidentClaude
from claude_agent_sdk import ClaudeAgentOptions

async def startup():
    worker = ResidentClaude.from_config(
        "/absolute/aw.yaml",
        target="claude",
        descriptor_file="/absolute/aw-claude.descriptor.json",
    )
    worker.listen()
    return worker

async def ask(worker, prompt):
    async with worker.create_client(ClaudeAgentOptions()) as client:
        await client.query(prompt)
        async for message in client.receive_response():
            yield message

async def shutdown(worker):
    await worker.close()
```

3. Attach by the worker PID and record the returned `application_id` (drain all
   response iterators and disconnect clients before calling `aw disconnect`, or
   it returns busy):

```bash
aw connect --config /absolute/aw.yaml --sdk-pid "$WORKER_PID"
aw disconnect --socket "$AW_SOCKET" --sdk-instance "$AW_SDK_INSTANCE"
```

Runtime capabilities:

- Use `aw_sdk_claude.create_sdk_mcp_server` for managed in-process MCP handlers,
  and catch `aw_sdk_claude.SubmissionDenied` around guarded queries. Admits
  `input.submit`, `tool.before` (`replace_input`), and `tool.after`
  (`replace_result`). The final security boundary uses the separate foreground
  entrypoint.
- Under `claude-resident-hooks`, if a native Bash `tool.before` check with
  `on_error: block` fails *after* the Provider starts and the Service confirms
  failure audit, cleanup, and ownership, Bash does not run, the model gets one
  tool error, and the same client stays usable in relay or direct mode. Failures
  before Provider start, malformed replies, or unconfirmed cleanup/ownership
  stop the client.

## Single-use Bash approvals

Prerequisites: Claude Agent SDK `0.2.88` with bundled CLI `2.1.161`, matching
`anolisa-aw-sdk` and `anolisa-aw-sdk-claude`, worker in its own process group,
and resident Messages relay (`tools=["Bash"]`, `setting_sources=[]`,
`permission_mode="default"`, verified `cwd`). Direct transport, managed CLI
launch, TypeScript, and MCP approvals are outside this profile.

1. In `aw.yaml`, enable `permission.request` for native `can_use_tool` prompts
   and/or a `tool.before` Provider returning `ask` for commands already allowed
   by native rules (set `approval_timeout_ms` on the event), then validate:

```bash
aw config validate --config /absolute/aw.yaml
```

2. After finalizing `aw.yaml`, compile the read-only `0400` Descriptor with
   `--profile claude-resident-approvals`:

```bash
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /absolute/aw.yaml --agent claude \
    --profile claude-resident-approvals > "$staged"
  install -m 0400 "$staged" /absolute/aw-claude-approvals.json
)
```

3. Start the worker with that matched pair and register
   `on_approval_requested=present` on `ResidentClaude.from_config`. Your
   presenter must display `toolCall.rawInputJson` verbatim with `toolCall.cwd`,
   scope the reply to the session and request ID, return `allow_once`,
   `reject_once`, or `cancelled`, and withdraw the UI on cancellation:

```python
from aw_sdk.claude import ResidentClaude
from claude_agent_sdk import ClaudeAgentOptions

async def present(request, cancel_event):
    # The application supplies this authenticated UI and withdraws it on cancellation.
    return await application.confirm_once(request, cancel_event)

worker = ResidentClaude.from_config(
    config_file, target="claude", descriptor_file=descriptor_file,
    on_approval_requested=present,
)
worker.listen()
client = worker.create_client(ClaudeAgentOptions(
    cwd=workspace, tools=["Bash"], setting_sources=[], permission_mode="default",
))
```

Approval boundaries:

- Native permission denials (including an application-supplied `can_use_tool`)
  still block calls approved at `tool.before`.
- The factory disables native background tasks and rejects
  `run_in_background: true`, competing hooks, extra tools, overlapping Bash in
  one session, missing streamed argument text, lossy CLI numbers, and changed
  working directories before presentation. Independent clients can await
  separate approvals concurrently.
- Auto-allowed calls skip the permission callback, so this profile offers no
  post-permission input replacement. Use `claude-resident-hooks` for unattended
  workers (approval policies fail admission there).

## Check user text before submission

1. Copy
   [the Claude submission configuration](../../../../../src/aw/crates/aw-service/examples/aw.claude-submission.yaml)
   to enable `scan_prompt` and `scan_user_input`, replace paths, and start
   `sec-core` separately.
2. Catch `aw_submission.SubmissionDenied` around `query` or resident
   `connect(prompt)` (rejected input has no response stream, and the same
   connected client stays usable for the next input).

| Factory path with checks enabled | Supported input |
| --- | --- |
| Foreground `async with create_client(options)` then `query` | String or one-message async iterable; one client per worker |
| Resident `connect(prompt)` and `query` | String or one-message async iterable; clients keep conversation between drained turns |
| Async message content | String or nonempty list of `{type: "text", text: "..."}` blocks |

Input rules:

- **Envelope limits**: Async envelopes require `type: "user"`, `message` with
  only `role: "user"` and `content`, and optional `session_id`, `uuid`, and
  `parent_tool_use_id: null`. AW consumes and closes the iterator before
  scanning. Multiple messages, media, unknown fields, blank text, inputs
  exceeding 256 KiB encoded AW input, or session labels outside `1..512` UTF-8
  bytes fail before submission.
- **Scan boundary**: All steps share one immutable snapshot, turn ID, and event
  budget. Text blocks are joined with newlines for scanning while the native
  message keeps original blocks. Checks run before native `UserPromptSubmit`
  Hooks (later Hook context or rewrites are outside this snapshot; only fresh
  user text is scanned).
- **Faults and lifecycle**: Audited recoverable Provider faults obey `on_error`
  (`block` or `report`); risk denials always block. Protocol, identity, Scope,
  audit, and uncertain-cleanup faults stop further submissions. Drain each
  accepted response before calling `query` again. With `can_use_tool`, connect
  without a prompt first and then call `query` (or pass the supported async
  message). Resident clients retire input records per check and exceed 1,024
  submissions; foreground bindings share a 1,024-claim cap with legacy tool
  events and must be recreated before reaching it.

## Task observation

With `evidence` enabled, each acknowledged managed session runs a bounded
observation worker that records configured Hook metadata and drains on close.
Failed evidence queries never block admitted tool calls. Pi and Claude SDK
retain `unverified` callback association and `unknown` coverage, never claiming
AgentSight history belongs to the SDK session. Empty tool policies add no
synthetic callbacks.
