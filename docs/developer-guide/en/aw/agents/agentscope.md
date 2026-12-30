# AgentScope SDK

[中文版](../../../zh/aw/agents/agentscope.md)

Use this guide to integrate AgentScope (`2.0.6` standalone baseline; QwenPaw
uses `2.0.10`) with AW via managed launch (`aw run`), application-owned startup
(`aw instance prepare`), or single-use tool approvals. Build AW with the
[integration tutorial](../integration.md) first, and run source examples from
`src/aw`.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed foreground worker | `aw run --agent agentscope` | `input.submit`, `tool.before`, `tool.after` (`replace_result`, `withhold_result`), `compact.before`, `check_skill`, `aw update`, `execution_factory` |
| Application-owned startup | `aw instance prepare` + `AwBridge().create_agent(...)` | Keep normal Python launch command; idle updates with `aw update` |
| Single-use approvals | `aw_sdk_agentscope.approval_agent` (`agentscope-factory-approvals`) | Interactive `permission.request` and `tool.before` `ask` approval on local static tools |

## Start AgentScope SDK

Prerequisites:

- Put your AgentScope Python environment's `python3` on `PATH` (or set `argv`
  to the absolute Python path plus your `.py` script or `-m MODULE`).
- In any existing application, call `AwBridge().create_agent(...)` in **every**
  public factory and pass your existing middleware list unchanged (trusted
  argument injection must precede AW middleware).

1. Run the offline example from `src/aw` (uses a deterministic model and local
   Echo tool; needs no credentials):

```bash
target/debug/aw run --config crates/aw-service/examples/aw.agentscope.yaml --agent agentscope
target/debug/aw service status --config crates/aw-service/examples/aw.agentscope.yaml
target/debug/aw service stop --config crates/aw-service/examples/aw.agentscope.yaml
```

2. Verify the default run allows Echo (`before` returns `false`, `after` returns
   `true`). To verify blocking, stop the Service, change the `before` command to
   `printf true`, and rerun—the tool is denied before execution and `after`
   observes the denial.

### Factory behavior, Tokenless, and compaction

- **Hook execution**: `tool.before` waits and can block before side effects.
  `tool.after` awaits one final `ToolResponse`, keeping success, error, or
  interruption without repeating stream chunks. Native parameter or permission
  rejections before `on_acting`, direct Toolkit calls, and external execution
  requests need separate integration. Readiness covers only the constructed
  Agent, not other factories. Each `aw run` owns one foreground worker (run
  multiple workers as separate launches); tool records retire per call and
  Scopes release at turn completion. See the
  [factory contract](../../../../../src/aw/docs/design/en/adapters/agentscope-adapter.md).
- **Tokenless PreTool and PostTool**: Copy the
  [SDK lifecycle example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml),
  replace paths, and map your Toolkit's exact tool names and argument pointers
  in `sec-core`. Security runs before Tokenless PreTool; completion observers
  and custom Hooks run before any trailing `replace_result` steps (in
  declared order when replacement is enabled; observe-only chains keep native
  reverse unwind order). PreTool denies the original call and returns full retry
  arguments so the retry passes native permissions and `sec-core` again;
  attributed RTK retries avoid double compression. Invalid replacement
  directives report failure and keep the original result. See
  [Tokenless behavior](../../../../user-guide/en/aw/tokenless.md).
- **Context compaction (`compact.before`)**: The managed `2.0.6` factory
  observes `compact.before` when AgentScope selects a nonempty history prefix
  before summary generation (empty first splits retry without triggering). The
  trigger is `unknown`. Direct `compress_context()` omits `turn_id` and requires
  selecting the event at launch; inside a reply, AW uses native `reply_id` and
  the active snapshot. Both paths run the private lease redactor first (a
  redaction failure skips delivery). Set `include_compaction_context: true` on
  the Provider binding to include `compaction_context.messages` (`scope: selected`,
  excluding reserved tail and summary instructions); selections that are
  unencodable, exceed 4,096 messages, or exceed 256 KiB compact UTF-8 JSON
  (checked before and after redaction) send metadata only. Observation never
  vetoes compaction. The separate approval factory does not expose this Hook.

## Start from the application

Use this workflow when your Python process keeps its own startup command. The
running Service must use this application's `aw.yaml` with an `agentscope`
target pointing to the same Python environment and entrypoint.

> [!IMPORTANT]
> Prepare a separate instance and construct a separate `AwBridge` in each OS
> worker **after** fork. Inherited bridges or bindings from a parent process
> cannot admit work.

1. Add one-time AW instance preparation before importing `AwBridge`, then
   construct every protected Agent with `AwBridge().create_agent(...)` (stop
   protected dispatch if preparation or factory creation fails):

```python
import json
import os
import subprocess
import sys

instance = json.loads(subprocess.check_output(
    ["aw", "instance", "prepare", "--agent", "agentscope"],
    text=True, timeout=30,
))
os.environ.update(instance["environment"])
sys.path[:0] = os.environ["PYTHONPATH"].split(os.pathsep)
from aw_agentscope import AwBridge
```

2. From the directory containing `aw.yaml`, start the application normally. From
   another terminal, inspect readiness (readiness appears after Agent
   construction) and apply updates once active replies drain:

```bash
python /absolute/application/worker.py
aw service status --config aw.yaml
aw update --agent agentscope
```

   For multiple workers, select one with `aw update --instance INSTANCE`.

3. In the application's `finally` block (after all reply streams and execution
   leases close), release the instance:

```python
subprocess.run(
    ["aw", "instance", "release", "--binding", instance["binding"]],
    check=True, timeout=10,
)
```

If all applicable events are optional and all steps use `best_effort`,
the registered worker can continue when Service fails. A failed tool
registration or cleanup leaves the native result available. AW skips the
remaining tool checks for that reply. A later reply can use AW again if
the same Service recovers. Private execution still requires its lease.

To add required checks, release the optional instance and prepare a new
one. An idle update that adds required checks fails with
`native_fallback_policy_conflict`. If Service cannot respond, the original
worker can release its local binding files. AW reports that Service cleanup
is unconfirmed. A live Service can reclaim the registration when the worker
exits.

## Check user input before a reply

Enable `input.submit` in the
[lifecycle configuration](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)
to run `sec-core` `scan_prompt` and `scan_user_input` before memory insertion or
model dispatch. AW uses AgentScope `2.0.6`'s `on_reply` middleware and checks
the effective input passed by earlier application middleware.

| Input to `reply` / `reply_stream` | Input check |
| --- | --- |
| Native `Msg` with role `user` | All `TextBlock.text` values, joined with newlines |
| `list[Msg]` | All user text blocks, in message order |
| System and assistant messages (including tool results); existing state/memory | Excluded from new user text |
| `None`, native confirmation, interruption, and external-result events | Native continuation; no new submission |
| Strings, arbitrary objects, user media, or non-text blocks | Rejected before execution with `ValueError` |

1. Always consume `reply_stream` completely or close it with
   `contextlib.aclosing`, and catch `aw_submission.SubmissionDenied`:

```python
from contextlib import aclosing
from agentscope.message import UserMsg
from aw_submission import SubmissionDenied

try:
    async with aclosing(agent.reply_stream(UserMsg("user", "hello"))) as stream:
        async for event in stream:
            handle(event)
except SubmissionDenied as error:
    show_rejection(str(error))
```

Input checking rules:

- **Denial and errors**: Policy denial raises `SubmissionDenied` with zero model
  calls and zero memory writes; after cleanup, the same Agent accepts new input.
  Provider faults follow `on_error` (`block` or `report`); unsupported shapes
  always fail before execution.
- **Scope and concurrency**: Each public reply (including pure model replies and
  continuations of parked replies) creates one AW turn ID and Scope. Keep
  history in Agent state; passing a user message again counts as a new
  submission. Direct `_reply` calls and nested sub-Agent dispatch are
  unsupported when checks are enabled. Concurrent replies on one Agent raise
  `CallbackFailure`; distinct Agents can run concurrently in one worker with
  isolated Scopes. An unconfirmed Scope close blocks new Scopes until bounded
  cleanup succeeds.
- **Strict after-result withholding**: When `tool.after` uses
  `on_error: withhold_result`, AW suppresses intermediate tool chunks and
  delivers the checked final text (or withheld placeholder) to both
  `reply_stream` and the model after all checks and cleanup finish.

## Check Chat Completions before sending

For the main inference in `reply` and `reply_stream`, use the factory above with
`agentscope==2.0.6`, `openai==3.46.0` and `httpx2==2.17.0`. Use the stock
`OpenAIChatModel` with the default async client for both primary and fallback.
The bridge checks streamed and non-streamed requests. Custom HTTP clients,
authentication hooks and redirects are outside this entry point. Automatic
compression summaries and direct model calls bypass the main inference path.

Both `aw run` and `aw instance prepare` check the package versions in the
configured Python environment. If a model client is missing or its version
differs, AW rejects policies that enable `model.before_request`. A rejected
idle update leaves the current policy active. Install the specified versions
and restart the worker before you retry the update.

Configure a Provider for `model.before_request`. For example, use the
[model allowlist](../../../../../providers/model-policy/README.md) with
`{"allow":{"chat-completions":["primary"]}}` in its `config`, replacing
`primary` with the exact permitted model name. To enforce the check, enable
a step with `block` and `on_error: block`, or use the example's
`admission: enforce`. With `on_error: report`, AW reports a Provider or
callback failure and continues while the Scope is valid and time remains.
All callbacks for one send share a deadline. If time expires, AW applies
each remaining step's `on_error` without starting another callback.
A mandatory check failure stops the send.

AW checks each send, including SDK retries and fallback, using the final
model name and a SHA-256 digest of the serialized body. One inference keeps
its request ID and increments the attempt number. A denial raises
`aw_submission.ModelRequestDenied` before that send and stops further retries
and fallback. Cancelling a pending check stops that send. With AgentScope's
default interruption handling, the reply ends as `interrupted` and the same
task can start a new reply. After an idle policy update, new and existing
Agents use the policy confirmed for each reply. Removing the route restores
native model dispatch.

## Task-private tool credentials

Pass `execution_factory` to `AwBridge.create_agent` to acquire one lease per
reply (even without `input.submit`), and pass `execution_environment()` into
every tool subprocess or client:

```python
import asyncio
from contextlib import asynccontextmanager
from aw_private import PrivateExecution, execution_environment

@asynccontextmanager
async def execution_factory():
    credentials = await credential_service.acquire()
    try:
        yield PrivateExecution(
            environment=credentials.environment,
            hook_environment=credentials.public_environment,
            secrets=credentials.secrets,
            redact=credentials.redact,
        )
    finally:
        await credentials.revoke()

agent = bridge.create_agent(
    name="worker", model=model, toolkit=toolkit,
    execution_factory=execution_factory,
)
# Inside an application tool:
process = await asyncio.create_subprocess_exec(command, env=execution_environment())
```

Lease rules:

- Provide a synchronous, idempotent `redact` callback covering complete result
  content and metadata. AW holds intermediate tool chunks, redacts the final
  `ToolResponse` before public Hooks and model delivery, and delivers one final
  chunk after Hook and invocation retirement. Native arguments and global worker
  env stay unchanged; Hooks see only `hook_environment`.
- Acquisition and revocation each have a 60-second timeout. AW reserves the
  reply before acquisition and releases it only after tool drain, child Scope
  close, and confirmed revocation. If revocation fails or times out, occupancy
  stays locked and rejects further replies until worker restart. See the
  [lease contract](../../../../../src/aw/docs/design/en/adapters/private-execution.md#agentscope-reply-factory).

## Update a resident worker

1. Pause new dispatch, let all `reply` / `reply_stream` calls finish, and
   explicitly close any partially consumed stream.
2. Apply the updated policy and verify status:

```bash
aw update --config current.yaml --agent agentscope --policy next.yaml
aw service status --config current.yaml
```

The existing Agent and its state stay intact. The next reply acquires the new
immutable policy snapshot (applying added or removed input and tool routes
together while keeping middleware order). Model execution, active tools, or
unconfirmed cleanup keep the instance busy. A lost scope-open response fences
later replies until worker restart; a confirmed child close with unconfirmed
reservation release retries before the next reply. AgentScope source identity
stays unverified (`coverage: unknown`). See
[policy updates](../deployment/policy-updates.md).

## Run multiple OS workers

1. Launch each worker in its own terminal with `aw run` under the same
   configuration and Linux user (each worker calls `AwBridge.create_agent()` and
   gets its own `instance_id`):

```bash
aw run --config current.yaml --agent agentscope
```

2. List ready instances, pause dispatch on the chosen worker, and update it by
   `instance_id`:

```bash
aw service status --config current.yaml
aw update --config current.yaml --instance INSTANCE --policy next.yaml
```

Stopping one launcher stops only its worker; stop the shared daemon after all
workers exit. Business-owned prefork/Gunicorn workers must register and build
independent factories after fork.

## Skill trust

Enable `check_skill` for `native:agentscope:Skill` using the
[shared security configuration](../../../../user-guide/en/aw/security.md#check-skills-before-loading).
AW resolves the Toolkit's actual selection (keeping native duplicate precedence)
and pins the checked object until invocation ends. AgentScope `2.0.6` skips BOM
manifests; direct file reads and automatic context injection need separate
policy boundaries.

## Single-use approvals in an application-owned factory

Prerequisites (AgentScope `2.0.6`):

- Use built-in `OpenAIChatModel(stream=False)` for both primary and fallback
  models (streaming models, custom model classes, and object-based parsers such
  as non-streaming `AnthropicChatModel` fail admission).
- Use the stock Toolkit with a static local inventory of `ToolBase.call` tools.
  Active groups with MCP clients or dynamic skill loaders are rejected for
  selected calls. State injection, tool middleware, MCP, and external execution
  are outside this profile (`post_permission: false`).

1. Install the optional AgentScope adapter and matching AW Python SDK, enable
   `permission.request` (with a tool selector for native confirmations) and/or a
   `tool.before` Provider step declaring `ask` (with `approval_timeout_ms`) in
   `/srv/app/aw.yaml`, and validate the configuration:

```sh
python -m pip install ./src/aw/sdk/python ./src/aw/sdk/python-adapters/agentscope
aw config validate --config /srv/app/aw.yaml
```

2. After finalizing `/srv/app/aw.yaml`, compile the read-only `0400` approval
   Descriptor against that exact configuration:

```sh
(
  set -e
  staged=$(mktemp)
  trap 'rm -f "$staged"' EXIT
  aw config descriptor --config /srv/app/aw.yaml --agent agentscope \
    --profile agentscope-factory-approvals > "$staged"
  install -m 0400 "$staged" /srv/app/agentscope.json
)
```

3. Start the application with that matched pair and wire `approval_agent` with
   your `present(request, cancel_event)` callback and `tool_cwd` resolver. Your
   presenter must display `request["toolCall"]["rawInputJson"]` and `cwd`,
   return `allow_once`, `reject_once`, or `cancelled`, and withdraw the UI when
   `cancel_event` fires:

```python
from aw_sdk_agentscope import approval_agent

def tool_directory(tool):
    if tool is report_tool:
        return report_tool.directory  # The absolute directory used by this tool.
    if tool is echo_tool:
        return None  # Echo is directory-independent.
    raise ValueError("Unknown tool directory")

async with approval_agent(
    config_file="/srv/app/aw.yaml", descriptor_file="/srv/app/agentscope.json",
    on_approval_requested=present, tool_cwd=tool_directory,
    name="assistant", system_prompt=prompt, model=model, toolkit=toolkit,
) as agent:
    await agent.reply(message)
```

Approval guarantees:

- Each selected call in `RequireUserConfirmEvent` gets an independent single-use
  `ConfirmResult` with no persistent rule; unselected confirmations stay on the
  normal event stream. Resume with `UserConfirmResultEvent` for the same reply
  (native vetoes still apply on resumption).
- The factory owns model-call, reply, and acting middleware, recording call ID,
  name, and raw `function.arguments` directly from the model response and
  rechecking tool object, raw JSON, and directory before dispatch. Unknown
  directories, repaired JSON, duplicate keys, Python-rounded decimals, and
  integers outside `[-2^63, 2^64 - 1]` stop the call (`9007199254740993`,
  `1000.5`, and Unicode keys are preserved). The ordinary managed factory
  rejects approval policies at admission.
