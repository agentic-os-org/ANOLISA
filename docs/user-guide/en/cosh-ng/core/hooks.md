# Hooks

[中文版](../../../zh/cosh-ng/core/hooks.md)

Hooks run a command around an Agent event. Use them for policy checks,
notifications, or extra context, and enable them only from a source you trust.

## Enable and manage Hooks

For `cosh-core`, declaring a Hook enables it by default; `hooks.enabled = true`
is optional. An explicit `hooks.enabled = false` disables config Hooks and emits
a warning when definitions are present. A system/user disable also prevents
Extension Hooks from auto-enabling. Core ignores the `[hooks]` section of a
project `.copilot-shell/config.toml`, including `hooks.enabled`. `--bare`
continues to disable all Hooks.

Define them in `~/.copilot-shell/config.toml`:

```toml
[[hooks.PreToolUse]]
name = "security-check"
command = "/usr/local/bin/my-security-hook"
matcher = "shell"
timeout = 60000
```

In the interactive terminal:

```text
/hooks
/hooks history
/hooks trust-project
/hooks enable <id>
/hooks disable <id>
```

Project Shell Hooks under `.cosh/hooks` do not run until the project root is
trusted. Use `/hooks untrust-project` to remove that trust. Shell Hook state is
session-local; Agent Hook state is persisted by the registry.

## Event names

| Event | When it runs | Can block? |
|---|---|---|
| `PreToolUse` | Before a tool call | Yes |
| `PostToolUse` | After a tool returns a result, including errors | Yes |
| `PostToolUseFailure` | After a failed tool call | No |
| `UserPromptSubmit` | When a prompt is submitted | Yes |
| `SessionStart` | After session initialization | No |
| `Stop` | When the Agent stops | Yes |
| `BeforeModel` / `AfterModel` | Around a model request | No |

`SessionStart` runs before the first prompt is handled: after `initialize` in a
persistent `cosh-core --headless` session, and in a one-shot
`cosh-core --headless PROMPT` run. Core does not run it for the one-shot
transport that `cosh-shell` owns (`--cosh-shell-transport`).

Use `matcher` to limit tool events. Hook commands receive one JSON object on
stdin. The object includes `hook_event_name`, `session_id`, `cwd`, and event
data such as `tool_name` and `tool_input`.
Calls rejected before execution because their tool arguments are malformed
still emit `PostToolUse` and `PostToolUseFailure` with the rejection error.
`tool_input` carries the decoded JSON value when it parses, or the raw argument
string when it does not.

For `PostToolUse`, read the top-level `is_error` boolean to check whether the
tool reported an error. For shell commands, `exit_code` contains the numeric
process status when available, including zero. It is omitted for timeouts,
signal exits and tools without a process status. A zero exit code can still
accompany a tool error, for example when output capture is incomplete.
The text remains in `tool_response.llmContent` and `tool_response.returnDisplay`.

## Return a decision

Write one JSON object to stdout:

```json
{
  "decision": "block",
  "reason": "Dangerous command",
  "systemMessage": "Command blocked by security policy"
}
```

`allow` continues, `block`/`deny` stops the operation, and `ask` requests user
confirmation. Exit code `2` also blocks. In `cosh-core`, config `PreToolUse`
Hooks fail closed on empty output, invalid JSON, timeout, or unexpected non-zero
exit unless that Hook explicitly sets `fail_open = true`. Extension Hooks may
return empty output on success; their execution errors still fail closed.
An Extension Hook may set `require_output_when_env` to an environment variable
name. Empty output then fails when that child variable is set to anything except
`0` or `false` (case and surrounding whitespace are ignored). Unset preserves
the existing behavior; empty or invalid values require output. The Hook's `env`
map overrides the inherited value. This lets an opt-in security mode require a
response while preserving the extension's default mode.
Cosh sets `COSH_HOOK_EMPTY_OUTPUT_POLICY` to `block` or `allow` for the policy
enforced on that invocation, overriding inherited and declared values. A Hook can
use this internal compatibility signal to reject a host that lacks the required
behavior. It is not an authentication mechanism or a user configuration option;
keep `fail_open = false` when an output failure must stop execution.
Return `{}` for an explicit passthrough from a config Hook.
The default timeout is 60 seconds; set a
shorter `timeout` when a check must be quick. Use `sequential = true` when
multiple Hooks for an event must run in order.

If a `PreToolUse` Hook changes the arguments through `hookSpecificOutput.tool_input`,
`cosh-core` checks the merged input against policy again. A patch can require
approval or block the call. It cannot lift an earlier denial or approval
requirement, including a Hook's `ask`. Approval prompts and execution audit
records reflect the final input. The `tool.requested` event retains the
original input hash.

When a Hook returns `ask`, it may include an optional `approvalReason`:

```json
{
  "decision": "ask",
  "approvalReason": "network access",
  "systemMessage": "Review the full command before approving"
}
```

`approvalReason` is the model-safe explanation returned in the tool error after
the user denies the request. Core trims, redacts, bounds, and deduplicates these
reasons for that tool call. Keep commands, permission previews, and secrets out
of this field; `reason` and `systemMessage` remain UI-only and are not copied
into the model-facing denial.

## Add context or child-process variables

`hookSpecificOutput.additional_context` adds text to the Agent context.
`PreToolUse` and `PostToolUse` append it to the tool result,
`PostToolUseFailure` appends it to the failing tool result, and
`UserPromptSubmit` / `SessionStart` add it as a context message. An `env` map
is injected into the Hook child only:

```toml
[[hooks.SessionStart]]
name = "load-context"
command = "/usr/local/bin/load-context"
env = { TEAM = "platform" }
```

The host process is not changed. Environment names must match
`[A-Za-z_][A-Za-z0-9_]*`; values are not printed. Extension Hooks use the same
config and protocol; see [Extensions](extensions.md).
