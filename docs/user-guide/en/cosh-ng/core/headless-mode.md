# Headless mode

[中文版](../../../zh/cosh-ng/core/headless-mode.md)

The installed `cosh` entry runs one bounded, non-interactive Core task. The
separate `cosh-core --headless` interface retains its JSONL protocol for
existing clients and frontend adapters.

## Public one-shot task

`cosh --headless` can answer questions and can use workspace files,
host commands, or MCP tools when granted. The full option list is available offline with
`cosh --headless --help`.
`--file-tools` and `--exec=host` are independent grants: enable either one,
or both.

The prompt is one non-empty UTF-8 argument, or `-` to read non-terminal stdin
through EOF. Input is limited to 1 MiB. A prompt argument does not consume
stdin.

On eligible Alibaba Cloud ECS instances, Cosh can use the instance identity
for automatic model access when no provider, endpoint, or credentials are
configured and automatic access is enabled. A provider configured with
`auth_source = "ecs_identity"` follows the same eligibility and preference checks.
See [Automatic model access on ECS](providers.md#automatic-model-access-on-ecs).

### With MCP tools

Use `--mcp SERVER` once per server to make its tools available to the task.

```bash
cosh --headless --mcp inventory --mcp metrics --output json \
  'Check the instance status using the inventory and metrics tools'
```

Define servers in the system or user [MCP configuration](../mcp.md). Cosh
connects only to the named servers and applies their tool allowlists and the
task's audit policy. A local stdio server also requires existing startup trust
and permission under the deployment's host execution policy. `--mcp` grants
the selected MCP tools independently of `--exec=host` and `--file-tools`.
MCP servers use their own resource permissions. The task timeout includes
server startup and tool calls. Cosh allows up to 500 ms of additional time to
close HTTP sessions on exit. An MCP server may continue work it has already
accepted after Cosh cancels the local task. Conflicting tool names across the
selected servers cause startup to fail.
An unavailable or unauthorized server returns `mcp_unavailable`. A deployment
policy that blocks a stdio server returns `execution_forbidden`.

When an MCP text result exceeds the preview limit, Cosh can retain the
received text and structured content after redaction. The agent receives a
preview and a result ID, then can read 4 KiB at a time with
`read_tool_result`, or use `tail: true` to see the end. The ID remains valid
after context compaction and expires when the task ends. Reading a result
uses one tool call and does not invoke MCP again.

This works with `--mcp` alone and also works when compaction is disabled.
The `cosh/read_tool_result` audit policy and the shared 32 MiB task retention
limit apply. If retention is unavailable, the preview explains why when it
is truncated. MCP messages larger than 1 MiB still fail at reception.

### With Skills

Pass `--skill NAME` once per installed [Skill](skills.md). Cosh loads the named
instructions before sending the first model request. User installations take
precedence over system installations. The configured `skills.system_paths`
are searched after the standard system roots. Project Skills, custom roots,
and extension Skills are excluded.

```bash
cosh --headless --skill service-health --skill incident-summary \
  --mcp inventory --output json - < prompt.txt
```

Skills supply instructions. Grant any MCP, file, or host command tools with
the corresponding options. A missing or disabled Skill, or an unreadable or
invalid Skill state file, returns `skill_unavailable` before the task contacts a
provider or MCP server.
The manifest must stay within its installed Skill root and be at most 1 MiB.
The combined rendered Skill context is limited to 100,000 bytes.

### Without command execution

No tools are granted by default; this suits Q&A, summaries, and design work:

```bash
cosh --headless 'Explain Linux load average'
cosh --headless --output json 'Give me a troubleshooting plan'
cosh --headless --output json - < prompt.txt
```

Grant file tools when the task needs to inspect or edit the workspace:

```bash
# Read-only: read_file, grep, glob, list_directory
cosh --headless --workspace "$PWD" --file-tools=read 'Find the startup entry'

# Read/write: also enables edit and write_file
cosh --headless --workspace "$PWD" --file-tools=write 'Fix the typo in the workspace config'
```

File tools default to `none`; `read` enables read, grep, glob, and directory
listing, while `write` also enables edit and write. Either grant requires an
existing `--workspace`. Core file operations are confined to that pinned
workspace, including protection against path and symlink escapes. On Linux,
both file grants require `openat2`, introduced in Linux 5.6. If the syscall is
unavailable, the task returns `workspace_unavailable` before contacting the
model. This kernel requirement applies to the built-in workspace file tools.
Public mode does not implicitly load global or project `.copilot-shell/CONTEXT.md` files.

### With command execution

Only an explicit `--exec=host` grants the `run_command` tool, allowing the
model to run commands such as `ps`, `git`, tests, and builds:

```bash
cosh --headless --workspace "$PWD" --exec=host \
  'Show the top 10 processes by memory usage'

cosh --headless --workspace "$PWD" --exec=host --timeout 10m \
  'Reproduce the failing test, find the cause, and rerun it'
```

Add file access when the task also needs to read or edit code:

```bash
cosh --headless --workspace "$PWD" --file-tools=write --exec=host --timeout 10m \
  'Reproduce the failing test, fix it, and rerun it'
```

Add `--retain-command-output` with `--exec=host` to let the agent recover
truncated command output during the task. The `read_tool_result` tool accepts
the ID shown in the preview. Use `tail: true` to inspect the end of the
redacted output. Retention is limited to 8 MiB per result and 32 MiB per task.
When output cannot be retained, the preview includes the reason.

Boundaries of `--exec=host`:

- `--exec=host` requires an existing `--workspace`.
- `run_command` takes a program and an argv array; it is not a shell string,
  but the model can invoke `/bin/sh -c` or `bash -lc`.
- Commands start in `--workspace` and run as the calling user; they do not
  elevate privileges.
- Each command is a separate process; cwd, environment changes, and shell
  variables do not persist. Its process group is cleaned up on exit, so do
  not rely on it to start long-lived background services.
- **This is not a Cosh sandbox.** Commands can access paths outside the
  workspace, modify files, and use the network.
- There is no controlling terminal and stdin is closed; interactive prompts
  fail and commands waiting for stdin read EOF immediately.
- Each command defaults to a 30-second timeout (the model can set `timeout_ms`);
  stdout and stderr are each capped at 32 MiB. A timeout or either cap kills
  the whole process group.
- These environment variables are removed: `DASHSCOPE_API_KEY`,
  `OPENAI_API_KEY`, `ALIBABA_CLOUD_ACCESS_KEY_ID`,
  `ALIBABA_CLOUD_ACCESS_KEY_SECRET`, and `ALIBABA_CLOUD_SECURITY_TOKEN`.
  Other environment variables are inherited; do not put credentials in
  variables that are not listed here.
- With no audit policy configured, there is no command allowlist; system or
  user policies can deny a command or require approval, and approval in
  headless fails the task.
- A nonzero exit status is returned to the model as a tool result so it can
  repair and retry.

### Permission matrix

| Task | Options | What the model can do |
|---|---|---|
| Q&A | no tool options | Generate text only |
| Read files | `--workspace PATH --file-tools=read` | Read, grep, glob, list directories |
| Edit files | `--workspace PATH --file-tools=write` | Read, edit, write files |
| Run commands | `--workspace PATH --exec=host` | Run programs subject to policy and OS permissions |
| Edit and verify | `--workspace PATH --file-tools=write --exec=host` | Files plus commands |

### Output and status

Text is the default stdout format. `--output json` emits one object with
`schema_version`, `status`, `error_code`, and `answer`. Exit `0` means
`completed`; exit `1` covers provider, authorization, policy, budget, timeout,
and cleanup failures; exit `2` is invalid input. The final answer is capped at
1 MiB. A deployment policy that blocks host execution fails the task with
`execution_forbidden`.
Cosh returns `auth_required` when credentials
are missing and automatic ECS access is unavailable. It also returns
`auth_required` when ECS access requires activation in OS Console.
Required user input returns `user_input_required` without sending a control
request. A tool requiring human approval returns `approval_required` without
sending a control request or starting later calls in that batch. Failure to
install the task's cancellation handlers returns `runtime_unavailable`, not a
policy-loading error, and exits with code `1` before Provider contact.

The `cosh` status describes the overall Agent run, not proof that a caller's
own acceptance check passed. Run that check separately in CI.

### Stream progress as JSONL

```bash
cosh --headless --output jsonl --mcp inventory 'Check the instance status'
```

Each stdout line is one JSON object with `schema_version: 1` and a `type`.
Read the lines as they arrive and use the terminal `result` to determine the
outcome. `--output json` remains available when you need one final answer.

| `type` | Fields |
|---|---|
| `assistant_delta` | `text` contains a fragment of visible model output. Join fragments in arrival order for the live transcript, which can include narration before a tool call. |
| `tool_started` | `call_id` identifies the invocation within the task. `name` is the registered tool name. MCP calls also carry `mcp_server`, the configured server name. |
| `tool_finished` | The same `call_id`, `name`, and optional `mcp_server`, plus `is_error`. An interrupted or timed-out call can end with a `result` before a `tool_finished` event. |
| `provider_retry` | Records a retry wait: the provider answered HTTP 429, 502, 503, or 504 with no reply content and the task is about to wait `delay_ms` before attempt `attempt`; the first attempt is 1. One record per wait, never for the final failure, which ends the task with `provider_error`. The record describes the announced upcoming attempt, not a guarantee: cancelling the task or reaching `--timeout` during the wait ends the task with `result` before that attempt starts. |
| `result` | `status` is `completed` or `failed`. `error_code` is `null` on success and a stable code on failure. This record carries no answer or diagnostic text. |

The stream exposes visible model text and tool metadata. Raw prompts, tool
arguments and results, and private model reasoning have no event fields.
The model can still quote data in its visible text. Tool grants, approval
rules, and exit codes are the same as in the other public output formats.
Progress records share a 1 MiB serialized budget. If the budget is exceeded,
Cosh ends the task with an `output_limit` result. A tool event that exceeds the
platform's atomic pipe record size also returns `output_limit`. If stdout is
blocked or closed, Cosh exits nonzero and the final result may be unavailable.
When reading from another transport, skip an unterminated trailing fragment.

### Timeouts, budgets, and deployment limits

The default timeout is 2 minutes for text/read tasks and 5 minutes when write
or host execution is enabled. Set `--timeout` to a positive integer duration in
seconds or minutes, such as `60m`. It covers the whole task, including result
output. A blocked or broken output pipe exits nonzero. The caller must treat a
missing or partial result as unknown. SIGINT and SIGTERM
cancel the task and clean up the supervised command group; JSON reports
`cancelled` when the output transport permits it. SIGKILL and processes that
deliberately leave the supervised group are not covered.

`--max-turns` limits provider generations and defaults to 12. `--max-tool-calls`
limits cumulative tool calls across the task and defaults to 30. Both options
accept integers from 1 to 4,294,967,295. When a tool batch exceeds the
remaining tool budget, Cosh skips the excess calls and ends the task with
`max_tool_calls`. A task that needs another generation after reaching its
generation limit ends with `max_turns`.

When an OpenAI-compatible provider cuts the final reply short, the task fails
with `response_truncated` (output token limit) or `response_filtered` (content
filter). Text output still prints the partial reply to stdout and the error to
stderr. JSON output carries the reason in `answer`. Use `--output jsonl` to also
receive the partial text as `assistant_delta` records.

Public mode does not load project runtime configuration, Hooks, or Extensions,
and does not write a resumable transcript. It uses
trusted user or system configuration without interactive login. Configured
providers can receive credentials from configuration or environment variables.
Non-interactive scripts do not load shell startup files such as `.zshrc`.
An administrator can set `[headless] allow_host_exec = false` in the protected
`/etc/copilot-shell/config.toml`. Setting `AGENT_SEC_COSH_SANDBOX_ALL_SHELL=1`
or `true` also rejects `--exec=host` before Provider contact. Existing system
and user configuration files must be readable regular files of at most 1 MiB.
Invalid configuration or untrusted system policy returns `policy_unavailable`.
Applicable system, user, and explicitly selected audit policies are enforced
together; an additional policy can only narrow the grants above. A nonempty
`COSH_AUDIT_POLICY` must name a readable regular policy file; missing or dangling
paths fail as `policy_unavailable`. Host commands are checked against both
`cosh/run_command` and existing `shell` rules with exact argv, using the supplied
program spelling and its basename. These checks do not inspect commands run
inside an authorized interpreter and do not provide sandboxing. Policy decision
versions are recorded without logging raw argv. The Shell entry also verifies
that its sibling Core has the same package version before starting the task.

## Core JSONL one-shot prompt

This is the lower-level JSONL entry. Tool and approval behavior follows Core's
`--tools`, `--allowed-tools`, and `--approval-mode`; it is not the
no-tools-by-default policy of the public one-shot task.

```bash
cosh-core --headless "Check disk usage; do not modify anything"
```

Core streams events, writes an `assistant` message, and finishes with a
`result` object. Use `--model`, `--approval-mode`, `--tools`, or
`--allowed-tools` when the script needs different settings.

## Long-running client

Start the process and send one JSON object per line:

```bash
cosh-core --headless
```

```json
{"type":"control_request","request_id":"init-1","request":{"subtype":"initialize"}}
{"type":"user","message":{"role":"user","content":"List files in current directory"}}
```

The first response is an initialization acknowledgement followed by a system
summary:

```json
{"type":"control_response","response":{"subtype":"success","request_id":"init-1","response":{"subtype":"initialize","capabilities":{...}}}}
{"type":"system","subtype":"init","session_id":"...","session_resumable":true,"model":"...","tools":[...]}
```

Keep the `session_id` only when `session_resumable` is `true`. A client should
read `stream_event` lines until the message stops, then consume the final
`assistant` and `result` messages.

## Control requests

Core may pause for a tool decision or user input. Reply with the same request
ID and a `control_response`:

```json
{"type":"control_request","request_id":"req-1","request":{"subtype":"can_use_tool","tool_name":"shell","input":{"command":"df -h"},"tool_use_id":"toolu-1"}}
{"type":"control_response","response":{"subtype":"success","request_id":"req-1","response":{"behavior":"allow","toolUseID":"toolu-1"}}}
```

Other Core requests include `ask_user`, `auth_required`, and the optional
`shell_evidence` request. Send `interrupt` to cancel the current request while
Core is waiting for an approval required by the tool policy before execution,
an answer to `ask_user`, or a `shell_evidence` response.

```json
{"type":"control_request","request_id":"interrupt-1","request":{"subtype":"interrupt"}}
```

Set `request.capabilities.can_handle_turn_cancelled` to `true` in
`initialize` to receive a `result` with `error_code: "turn_cancelled"`
when one of these waits is interrupted. Wait for that result before sending
the next user request on the same process. To close the process, send
`shutdown` at the idle boundary.

```json
{"type":"control_request","request_id":"stop-1","request":{"subtype":"shutdown"}}
```

If credentials are missing, answer `auth_required` with the selected
`provider_id`, its `values`, and `persist` according to the provider form. See
[Providers](providers.md) for the available choices.

## Resume or compact a session

```bash
cosh-core --headless --resume <session-id>
cosh-core --headless --resume <session-id> --compact
```

The ID is workspace-scoped. The workspace is the current directory unless the
frontend passes `--workspace <path>`. Set `session.auto_persist = false` to keep
history only in memory; such a session is not resumable.

## Results and errors

Successful turns end with a result like:

```json
{"type":"result","subtype":"success","is_error":false,"session_id":"...","duration_ms":1234}
```

The optional `result` field is omitted on success.

Check for `error_code: "turn_cancelled"` before handling generic error results.
Failure results use `is_error: true` and include `errors`. Session load and
persistence failures also include `session_error_code` and `session_error_phase`. Invalid
JSONL input produces an error result and exits with a non-zero status. Keep
stdout reserved for protocol messages; diagnostics are logged separately.

See the developer [IPC protocol reference](../../../../../src/cosh-ng/docs/design/en/ipc-protocol.md#cosh-core-headless-jsonl-cancellation) for the result frame and v1 compatibility behavior.
