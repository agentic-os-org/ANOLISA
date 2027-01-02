# Agent tools

[中文版](../../../zh/cosh-ng/core/tools.md)

The model can use a bounded set of built-in tools. Approval mode, explicit
allow-lists, and Hooks still decide whether a call runs.

## Built-in tools

| Kind | Tools | Typical use |
|---|---|---|
| ReadOnly | `read_file`, `read_many_files`, `grep`, `glob`, `list_directory` | Inspect files and paths |
| FileEdit | `edit`, `write_file`, `save_memory` | Change files or save a memory |
| ShellExec | `shell` | Run a shell command |
| Network | `web_fetch` | Fetch an HTTP resource |
| Other | `skill`, `todo`, `ask_user_question` | Reuse instructions, track work, ask the user |

`cosh_shell_evidence` is available only when Core starts with
`--enable-shell-evidence-tool`. Connected MCP tools use names such as
`mcp__<server>__<tool>`; Extensions may add their own external names.

`read_file` returns at most 1,000 lines or 25,000 bytes per call. When lines are
left, the result ends with the total and the `offset` to continue from. An
`offset` past the end of the file is an error.

`edit` requires an exact match for `old_string`, including whitespace. By
default the match must be unique: `aba` occurs twice in `ababa`, so `edit`
leaves the file unchanged. Include more surrounding text to identify one
occurrence. With `replace_all=true`, `edit` replaces non-overlapping matches
from left to right: replacing `aba` with `X` in `ababa` produces `Xba`.
If a multi-line `old_string` uses only LF line endings and has no exact match,
`edit` tries it again with CRLF and writes `new_string` with CRLF too. An
`old_string` that contains `\r` is only matched exactly.

## Persistent memories

`save_memory` adds a fact to `.copilot-shell/CONTEXT.md` under the project root
by default. With `scope="global"`, it uses the home directory instead. An
already saved fact is not added again.

Core skips a context file larger than 64 KiB (65,536 bytes) when loading a
session. Each scope has its own limit. If the current file or the proposed
Markdown exceeds it, the save fails and existing bytes stay intact. Shorten
the fact or reduce the file size before retrying.

Saves stage and sync the updated context before replacing the existing file.
An error before replacement preserves the existing bytes, so a later retry can
add the fact after storage recovers. If replacement succeeds but syncing the
parent directory fails, the tool reports the memory as saved and warns
that the directory sync failed. You do not need to repeat the save.

Concurrent saves lock `.copilot-shell/.cosh-memory.lock` before opening the
current context. Keep the lock file while any Core instance is running. Use the
updated version and the same OS account for all concurrent writers. The lock
is private to its owner. Older versions lock the context inode and do not
share this coordination.

Core still rejects symbolic links at `.copilot-shell` or `CONTEXT.md` and
requires a regular context file. It refuses updates to files with multiple
hard links to keep their contents in sync.

Atomic replacement requires read, creation and replacement permission in the target
directory. It preserves Unix mode bits. The new inode does not inherit owner,
group, ACLs or extended attributes. The Markdown format is unchanged, so
rollback needs no data migration. Stop concurrent writers before downgrading.

## Approval choices

| Core mode | ReadOnly | FileEdit | Shell, network, MCP, external |
|---|---|---|---|
| `trust` | Run | Run | Run |
| `auto` | Run | Run (asks on sensitive writes) | Ask |
| `recommend` | Run | Ask | Ask |

In `auto` mode, sensitive `FileEdit` calls still ask for approval: `write_file`
with sensitive content, and `save_memory` with `scope: "global"` or a
secret-bearing fact. Unknown tool names are denied. Core and the interactive shell use
`recommend`, `auto`, and `trust`; legacy `balanced`, `suggest`, and `strict`
inputs normalize to `recommend`.

## Limit what the model sees

Use `--tools` for exposure and `--allowed-tools` only for exact names that
should bypass approval:

```bash
cosh-core --headless --tools read_file,grep,ask_user_question
cosh-core --headless --tools empty
cosh-core --headless --allowed-tools mcp__search__query
```

Allow-listing `shell`, a network tool, or an external tool grants real
authority. Keep the list as narrow as the task requires.

## Workspace and output limits

File-reading tools are rooted in the workspace captured when Core starts. A
later shell `cd` does not change that boundary, and paths that escape it are
rejected. Search results are bounded and report truncation when they are not
complete. MCP output entering Agent context is limited to 64 KiB.

For both forms of invocation failure (a tool result marked as an error or an
error returned by the invocation itself), Core keeps at most 25,000 bytes and
1,000 lines of the original error text. If the text exceeds either limit, Core
appends a truncation notice.

See [MCP setup](../mcp.md) for external tools and [Extensions](extensions.md)
for extension-provided tools.
