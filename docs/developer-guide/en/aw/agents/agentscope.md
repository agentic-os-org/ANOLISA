# AgentScope SDK

[中文版](../../../zh/aw/agents/agentscope.md)

Run source examples from `src/aw`; build AW with the [integration tutorial](../integration.md) first.

## Start AgentScope SDK

The managed 2.0.6 factory observes `compact.before` when AgentScope selects a
nonempty history prefix, before summary generation. An empty first split can
retry with a smaller reserve. Only the selected prefix triggers observation.
The trigger is `unknown` because the split carries no caller intent. Direct
`compress_context()` calls omit the turn ID and require selection at launch.
Inside a reply AW uses the native `reply_id` and the current policy snapshot.
Both paths apply the private execution lease's redactor before delivery.
A redaction failure skips delivery. The separate approval factory does not
expose this Hook.

Set `include_compaction_context: true` on the structured Provider binding to
receive the selected prefix in `compaction_context.messages` with scope
`selected`. This excludes the reserved tail and the summary instructions.
An unencodable selection or one exceeding 4,096 messages or the 256 KiB
snapshot budget in compact UTF-8 JSON produces metadata alone. AW checks the
budget again after redaction. If the redacted snapshot exceeds the limit,
all observers receive only the attempt metadata. Observation cannot veto compaction.

The verified standalone baseline is AgentScope 2.0.6; QwenPaw's verified runtime
uses AgentScope 2.0.10. Other releases can use the same public factory and middleware
contract. `argv` selects the SDK environment's Python and a `.py` application or
`-m MODULE`. AW records the installed version, supplies `aw_agentscope` and a
protected runtime configuration, and awaits a receipt after the real public
factory has installed middleware.

From `src/aw`, with that environment's `python3` on PATH:

```bash
target/debug/aw run --config crates/aw-service/examples/aw.agentscope.yaml --agent agentscope
target/debug/aw service status --config crates/aw-service/examples/aw.agentscope.yaml
target/debug/aw service stop --config crates/aw-service/examples/aw.agentscope.yaml
```

The example uses a deterministic offline model and a local Echo tool. It needs no
credentials. Its before Boolean Hook returns false (no block match) and after
returns true (observe). Change the before command to `printf true` to deny the
tool; the native final response becomes denied and after observes that denial.
For a resident worker, apply policy changes between replies with `aw update`.

For an existing application, use `AwBridge().create_agent(...)` in **every** public
factory, passing the existing middleware list unchanged. Existing trusted
argument injection must precede the appended AW middleware. A readiness receipt
covers the constructed Agent, not other factories or direct dispatch routes.
The [factory contract](../../../../../src/aw/docs/design/en/adapters/agentscope-adapter.md) details
ordering, budgets, invocation identity and coverage.

Before waits and can block before a tool side effect. After awaits one final
`ToolResponse`, preserving success, error or interruption without repeating
stream chunks. Native parameter/permission rejections before `on_acting`, direct
Toolkit calls and external execution requests need separate integration. The
launcher owns one foreground worker per `aw run`; multiple workers use separate
launches on the same daemon. Forking Gunicorn supervisors and automatic child
attachment remain outside this factory contract. Tool invocation records are retired after each call; each factory reply releases its Scope at turn completion.

For PreTool retry suggestions and final PostTool compression, copy the
[SDK lifecycle example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml),
replace all paths and map your Toolkit's exact tool names/argument pointers in
sec-core. It runs security checks before Tokenless PreTool, observes the original
completed response, then compresses one successful text slot. Keep custom/native
after Hooks before the final compression step; with replacement enabled AW runs
this chain in declared order. Native and observation Hooks cannot replace the
response; only the final admitted structured replacement step can change its
model-visible text. Reported Hook failures retain the original input for subsequent
steps. Observe-only chains keep native reverse unwind order.

PreTool denies the original call and returns full retry arguments to the model;
each new attempt passes native permissions and sec-core again. An attributed RTK
retry avoids double compression even with a new call ID. See [Tokenless behavior](../../../../user-guide/en/aw/tokenless.md)
for text-slot eligibility, failure handling and telemetry configuration. Invalid
final-response replacement directives report failure and retain the original result.

## Start from the application

A Python application can prepare its own AW instance before importing `AwBridge`
and continue to use its normal startup command. The existing service must use
this application's `aw.yaml`, with an `agentscope` target selecting the same
Python environment and entrypoint. Add this preparation once and restart the
application:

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

Construct every protected Agent with `AwBridge().create_agent(...)`, as above.
Readiness follows actual Agent construction; preparation alone does not mark the
worker ready. Preparation or factory failures must stop protected dispatch.

From the directory containing `aw.yaml`, start the application normally. Use
another terminal to inspect it and apply changes from the same configuration:

```bash
python /absolute/application/worker.py
aw service status --config aw.yaml
aw update --agent agentscope
```

Pause new replies and fully drain active replies before updating. The next reply
adopts the updated input and tool routes through the existing resident factory.
For multiple workers, select one with `aw update --instance INSTANCE`.
After all reply streams and execution leases close, release the instance in the
application's `finally` block:

```python
subprocess.run(
    ["aw", "instance", "release", "--binding", instance["binding"]],
    check=True, timeout=10,
)
```

Each OS worker prepares its own instance after fork and constructs its own bridge.
A bridge or prepared binding inherited from a parent process cannot admit work.

## Check user input before a reply

Enable `input.submit` in the [lifecycle configuration](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)
to run sec-core `scan_prompt` and `scan_user_input` before memory insertion or
model dispatch. The factory uses AgentScope 2.0.6's native `on_reply` middleware
and a public `Agent` subclass for reply lifetime. Existing application middleware
keeps its order; AW checks the effective input passed by that middleware.

| Input to `reply` / `reply_stream` | Input check |
| --- | --- |
| Native `Msg` with role `user` | All `TextBlock.text` values, joined with newlines |
| `list[Msg]` | All user text blocks, in message order |
| System and assistant messages (including tool results); existing state/memory | Excluded from new user text |
| `None`, native confirmation, interruption and external-result events | Native continuation; no new submission |
| Strings, arbitrary objects, user media or non-text blocks | Rejected before execution with `ValueError` |

Keep history in the Agent state; a user message explicitly passed again counts
as a new submission. Direct private `_reply` calls and nested sub-Agent dispatch
are unsupported when checks are enabled. Concurrent replies on the same Agent
raise `CallbackFailure`; distinct Agent instances may run concurrently in one
foreground worker with isolated turn scopes. With no input route, the factory
retains native input semantics; each reply still uses its own Scope.

A policy denial raises `aw_submission.SubmissionDenied`; it makes no model
request and inserts no input into memory. Provider errors obey `on_error: block`
or `report`. Unsupported input shapes always fail before execution. After cleanup,
the same Agent can accept another input. Each public reply call creates one AW
turn ID and Scope, including pure model replies. All input steps share that turn
and budget; tool calls use its ledger. Normal return, denial, exceptions and
cancellation release it. An unconfirmed close blocks further scope allocation
until the bounded cleanup retry succeeds.

Consume `reply_stream` fully or explicitly close it in the consuming task when
stopping early. Wrap it with `contextlib.aclosing`:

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

A parked native reply and its later continuation are separate AW turns. Completed
`tool.after` routes with `on_error: withhold_result` suppress intermediate tool
chunks and publish the checked final content after all checks and invocation
cleanup. Both `reply_stream` consumers and the model receive the adopted text or
the withheld placeholder. Targets with no strict after route retain native intermediate chunks.

## Check Chat Completions before sending

For the main inference in `reply` and `reply_stream`, use the factory above with
`agentscope==2.0.6`, `openai==3.46.0` and `httpx2==2.17.0`. Use the stock
`OpenAIChatModel` with the default async client for both primary and fallback.
The bridge checks streamed and non-streamed requests. Custom HTTP clients,
authentication hooks and redirects are outside this entry point. Automatic
compression summaries and direct model calls bypass the main inference path.

Configure a Provider for `model.before_request`. For example, use the
[model allowlist](../../../../../providers/model-policy/README.md) with
`{"allow":{"chat-completions":["primary"]}}` in its `config`, replacing
`primary` with the exact permitted model name. To enforce the check, enable
a step with `block` and `on_error: block`, or use the example's
`admission: enforce`. A reported Provider failure can still allow a send.

AW checks each send, including SDK retries and fallback, using the final
model name and a SHA-256 digest of the serialized body. One inference keeps
its request ID and increments the attempt number. A denial raises
`aw_submission.ModelRequestDenied` before that send and stops further retries
and fallback. Cancelling a pending check stops that send. With AgentScope's
default interruption handling, the reply ends as `interrupted` and the same
task can start a new reply. Removing the route restores native model dispatch.

## Task-private tool credentials

Pass `execution_factory` to `AwBridge.create_agent` to acquire one application
lease per reply, including replies without `input.submit`. Use the shared
`aw_private.PrivateExecution` contract. Each tool must explicitly pass
`execution_environment()` when creating its subprocess or client.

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

`credential_service`, `model`, `toolkit` and `command` are application-owned.
The synchronous redactor must cover complete result content and metadata and be
idempotent. AW withholds tool chunks, then redacts the completed `ToolResponse`
before public Hooks and model delivery. Stream consumers receive one final chunk
after all Hooks and invocation retirement complete. Native arguments and the worker's
global environment remain unchanged. Hooks receive only `hook_environment`.

AW reserves the reply before acquisition and releases it after native tool drain,
child Scope closure and confirmed credential revocation. Acquisition and revocation
each have a 60-second limit. A failure or timeout in revocation retains occupancy
and rejects subsequent replies until worker restart; late completion remains owned
and is never dispatched as a new task. See the [lease contract](../../../../../src/aw/docs/design/en/adapters/private-execution.md#agentscope-reply-factory).

## Update a resident worker

Ordinary `aw run` supports policy updates after all `reply` / `reply_stream` calls
and their cleanup complete. Keep the Agent and its state; the next reply obtains
an immutable policy snapshot before checking input or dispatching tools. Existing
application middleware retains its ordering. Adding or removing input routes and
tool routes takes effect together.

```bash
aw update --config current.yaml --agent agentscope --policy next.yaml
aw service status --config current.yaml
```

Pause dispatch before updating. Model execution, active tool tasks and unconfirmed
cleanup keep the instance busy. Explicitly close partially consumed reply streams.
A lost scope-open response fences later replies until the worker is restarted; a
confirmed child close with an unconfirmed reservation release is retried before
the next reply. Each acknowledged reply scope owns bounded callback observation
and drains it before close. AgentScope source identity remains unverified, so
coverage stays unknown.
See [policy updates](../deployment/policy-updates.md) for eligible configuration
fields and revision selection.

## Run multiple OS workers

Start each worker with its own `aw run`, using the same configuration and runtime
user. Each worker constructs its Agent through `AwBridge.create_agent()` and has
its own instance identity, readiness receipt and launch directory.

Run this command in each worker's terminal:

```bash
aw run --config current.yaml --agent agentscope
```

List the ready instances and update one selected worker after pausing its task
dispatch. Replace `INSTANCE` with that worker's `instance_id` from status:

```bash
aw service status --config current.yaml
aw update --config current.yaml --instance INSTANCE --policy next.yaml
```

Stopping one launcher terminates and drains its worker; other workers retain their
identity, policy and sessions. Stop the shared daemon after every worker exits.
Business-owned prefork/Gunicorn workers need independent registration and factory
adoption; inheriting one `AwBridge` across OS processes is unsupported.

## Skill trust

Enable `check_skill` for `native:agentscope:Skill` through the
[shared security configuration](../../../../user-guide/en/aw/security.md#check-skills-before-loading).
AW resolves the actual Toolkit selection, retains its native duplicate precedence,
and pins the checked object until the invocation finishes. AgentScope 2.0.6
skips BOM manifests. Direct file reads and automatic context injection require
separate policy boundaries.

## Single-use approvals in an application-owned factory

For AgentScope 2.0.6, install the optional adapter and its matching AW Python SDK in
the application's environment. Build the deployment descriptor against the configuration
used by the running Service. From this source checkout:

```sh
python -m pip install ./src/aw/sdk/python ./src/aw/sdk/python-adapters/agentscope
aw config descriptor --config /srv/app/aw.yaml --agent agentscope \
  --profile agentscope-factory-approvals > /srv/app/agentscope.json
chmod 600 /srv/app/agentscope.json
```

Enable `permission.request` with a tool selector for the native permission path.
For policy-triggered approval, enable a `tool.before` Provider step with an
admitted `ask` effect. The optional event field `approval_timeout_ms` limits the
human decision time. Install the application's presenter before serving replies:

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

The application supplies `present(request, cancel_event)` and the native Agent
arguments. Display `request["toolCall"]["rawInputJson"]` and `cwd`, and return
`allow_once`, `reject_once`, or `cancelled`. Withdraw the UI when the SDK signals
cancellation. Each selected call in `RequireUserConfirmEvent` gets its own decision.
The factory resumes with individual `ConfirmResult` objects and no persistent
permission rule. Unselected native confirmations stay on the application's ordinary
event stream. Resume with a `UserConfirmResultEvent` for the same reply. The factory
retains the original arguments for unfinished calls, including pending siblings.
A native veto also applies on resumption.

Use the built-in `OpenAIChatModel(stream=False)` for both the primary model and any
fallback. Its Chat Completions parser passes the HTTP response's
`function.arguments` string directly to `ToolCallBlock.input`. The factory records
the call ID, name and argument text from the current model response and checks them
before presenting or dispatching the call. Streaming models, custom model classes
and object-based parsers such as non-streaming `AnthropicChatModel` fail at
admission. The factory owns the model-call middleware for this profile.

The verified dispatch path uses the stock Toolkit with a static local inventory.
Active groups with MCP clients or skill loaders can suspend during tool lookup and
are rejected for selected calls. Local tools must implement
`ToolBase.call`. The adapter owns reply and acting middleware. It checks the tool
object, raw JSON and effective directory again before dispatch. Unknown directories,
repaired JSON, duplicate keys and decimals rounded by Python stop the call.
Integers such as `9007199254740993`, fractions such as `1000.5`, and Unicode
keys retain their values. The shared AW wire contract accepts integers from
−2⁶³ to 2⁶⁴−1 inclusive. Larger magnitudes are rejected before presentation.
State injection, tool middleware, MCP and external execution are outside this approval profile. It advertises `post_permission: false`.
The ordinary managed factory keeps its default capabilities and rejects an approval
policy at admission.
