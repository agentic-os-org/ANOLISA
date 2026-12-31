# Qoder CLI

[中文版](../../../zh/aw/agents/qoder.md)

Use this guide to integrate Qoder CLI (`1.1.64` verified baseline; `1.1.73` for
live terminal attachment; `1.1.91` for `compact.before`) with AW via managed
launch (`aw run`), native startup Hooks (`aw instance setup`), or live TUI
attachment (`aw connect --pid`). Build AW with the
[integration tutorial](../integration.md) first, and run source examples from
`src/aw`.

Choose your integration mode:

| Mode | Entrypoint | Key capabilities |
| --- | --- | --- |
| Managed TUI / print mode | `aw run --agent qoder` | `input.submit`, `tool.before`, `tool.after`, `compact.before` (fixed TUI on `1.1.64`/`1.1.91`), `--native-settings` merge |
| Preinstalled native startup | `aw instance setup --agent qoder` + normal `qoder` / `qodercli` | Multi-process shared profile, `aw update --instance` while idle, clean `--remove` |
| Live terminal attachment (`1.1.73`) | `aw connect --agent qoder --pid "$QODER_PID"` | Attach exclusive private-HOME TUI before first request; idle `aw update` and `aw disconnect` |

## Build and start Qoder

Prerequisites: Build AW on Linux with `rustup` and the repository's pinned
toolchain (not yet published via `anolisa install` or RPM), and install Qoder
CLI separately (`--settings`, literal `args` command Hooks, `PreToolUse`/
`PostToolUse`, callback identity, and exit-code-2 denial are required).

1. From `src/aw`, build AW, verify `qodercli`, validate the
   [neutral Qoder example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.qoder.yaml),
   and start Qoder:

```bash
cargo build --locked -p aw-cli --bin aw
qodercli --version
target/debug/aw config validate --config crates/aw-service/examples/aw.qoder.yaml
target/debug/aw run --config crates/aw-service/examples/aw.qoder.yaml --agent qoder
```

   To pin a specific binary path, configure a target under `spec.agents` (target
   name is free-form; `adapter: qoder` selects the framework):

```yaml
agents:
  qodercli:
    adapter: qoder
    argv: [/absolute/path/to/qodercli]
```

2. Exercise both callbacks by passing a read-only tool prompt after `--` (a
   reply without a tool call skips tool Hooks):

```bash
target/debug/aw run --config crates/aw-service/examples/aw.qoder.yaml --agent qoder -- -p 'Read the current directory name with a tool.'
```

3. Check or stop the shared daemon after Qoder exits:

```bash
target/debug/aw service status --config crates/aw-service/examples/aw.qoder.yaml
target/debug/aw service stop --config crates/aw-service/examples/aw.qoder.yaml
```

Runtime notes:

- **Audit projection**: Both `PostToolUse` and `PostToolUseFailure` enter
  `tool.after`. Public audit records derive `resultStatus` from exit/signal/
  interruption fields and `resultDigest` from normalized output; missing
  metadata remains `projection_unavailable` during
  [audit export](../reference/cli.md).
- **Context compaction (`compact.before`)**: On CLI `1.1.64` and `1.1.91`,
  managed TUI with fixed policy supports `compact.before` (`best_effort` or
  `effects: [observe]` + `on_error: report`). Native `PreCompact` waits within
  one budget with a shared operation ID, sending session and trigger only
  (omitting transcript content, paths, and custom instructions); failures leave
  compaction running. Print, preinstalled, and reloadable entries do not
  advertise this event.

## Resume a saved conversation

After the previous process exits, set `SESSION_ID` to the saved Qoder session ID.
Run one of these commands in the original working directory.

For a managed launch from `src/aw`, put `--resume` after the AW separator `--` and before `-p`.

```bash
target/debug/aw run --config crates/aw-service/examples/aw.qoder.yaml --agent qoder -- --resume "$SESSION_ID" -p 'Summarize our previous conversation.'
```

With preinstalled startup Hooks, run Qoder directly.

```bash
qodercli --resume "$SESSION_ID" -p 'Summarize our previous conversation.'
```

Qoder restores the conversation. AW applies the current launch policy to
new input and tool calls. Provider events keep the original session ID.
AW also accepts `--resume=<id>`. It rejects an empty ID, bare `--resume`,
`-r`, `--continue`, and `-c`.

## Single-use tool approvals

The standalone `qoder` CLI adapter rejects `permission.request` and
`tool.before` `ask` policies across managed launch, preinstalled Hooks, and TUI
attachment. On CLI `1.1.64` and `1.1.91`, native `PermissionRequest` omits
`tool_use_id` (`1.1.91`), delivers parsed/rounded `tool_input` (for example
`1234.5678901234567890123` arrives as `1234.567890123457`), and reports launch
cwd even after `cd`, so standalone command Hooks cannot guarantee single-use
approval integrity. For single-use Bash approvals, use the
[Qoder SDK guide](qoder-sdk.md#single-use-bash-approvals).

## Prepare native startup

Set `argv[0]` to the actual `qodercli` executable. Use canonical paths for
`$HOME/.qoder` and the startup directory. Both directories must belong to
the current user and have mode `0700`.

Before each `aw instance setup` or `aw instance setup --remove`, stop Qoder.
Stop other programs that write `$HOME/.qoder/settings.json` and close all
writable handles to that file. Do not modify or replace AW's temporary files.
After the command finishes, reopen the current settings file by path before
editing it. Online attachment, probes and detachment can run with Qoder active.

1. Install the startup Hooks. After setup succeeds, start `qoder` in TUI or print mode.

```bash
mkdir -p "$HOME/.local/state/aw"
target/debug/aw instance setup --config aw.yaml --agent qoder \
  --directory "$HOME/.local/state/aw/qoder-startup"
qoder
# Or use native print mode:
qoder -p 'Review this harmless prompt.'
```

   `SessionStart` prepares and confirms each process independently (each PID
   gets its own binding so multiple Qoder processes share the prepared profile).
   Missing or stale startup bindings block input and before-tool callbacks.

   When all applicable events are optional and all steps use `best_effort`,
   a version probe timeout or Service connection failure during preparation
   leaves the verified session in native mode. Restart Qoder to try AW again.
   After registration, a failed AW callback lets Qoder continue with its
   native permission checks and results. AW allows two seconds for each
   policy lookup. Cleanup has a separate deadline. To add required checks,
   start a new instance. A live update that adds these checks returns
   `native_fallback_policy_conflict`.

2. While an instance is idle, edit permitted policy fields and run:

```bash
target/debug/aw update --config aw.yaml --instance INSTANCE_ID
```

   Print requests keep their startup policy; custom settings sources, disabled
   Hooks, worktrees, and remote entrypoints remain unsupported.

3. After all owners exit, close the settings writers and writable handles as
   described above. After an abnormal exit, wait for Service cleanup to finish.
   Remove the startup Hooks:

```bash
target/debug/aw instance setup --remove --config aw.yaml --agent qoder \
  --directory "$HOME/.local/state/aw/qoder-startup"
```

   Removal refuses live owners, removes exact installed AW Hook groups (restore
   any manual edits to AW groups first), and preserves user settings. See
   [independent instances](../deployment/independent-instances.md) for TUI
   attachment.

### Recover from a setup or removal error

Keep Qoder stopped during recovery. The directory lock coordinates only AW
setup and removal in the same startup directory. AW rejects conflicts it
detects before publication. After a settings exchange, AW keeps the displaced
file and reports its path if directory sync fails, the file cannot be read
safely or its contents differ from the original.

AW can miss concurrent edits. Writes through an old handle can go to a file
that AW has already removed. AW cannot guarantee recovery of these writes
or of files placed at AW's internal temporary paths.

- If AW reports a displaced settings file, check its ownership and permissions. Compare the file with `$HOME/.qoder/settings.json`. Merge the user edits you want to keep.
- If AW kept the startup descriptor, use the removal command in step 3 with the original setup arguments. Check that your own Hooks remain in the settings.
- If another writer replaces the descriptor at its normal path during cleanup, AW tries to restore that replacement without overwriting a newer file. If AW reports a recovery path, compare both files and check which configuration the Hooks reference.

## Check user submissions

Ordinary print, TUI, reloadable, and attached TUI routes support `input.submit`
via Qoder's `UserPromptSubmit` command Hook. Add `sec-core` `scan_user_input`
from [submission checks](../../../../user-guide/en/aw/security.md#check-user-submissions):

- A `block` effect or `on_error: block` fault exits the Hook with code `2` and
  prevents the model request (`on_error: report` records failure and continues).
- Native `session_id` and `request_set_id` correlate steps across one
  submission. Existing native Hooks stay enabled; context they add later is
  outside this snapshot.
- Ordinary CLI bindings retain replay records for at most **1,024 distinct
  checked submissions**; start a fresh CLI session before reaching the cap.

## Manage a native terminal session

Prerequisites (Qoder CLI `1.1.73`): Start the terminal normally with an
exclusive private `HOME` profile (print mode, headless fast hooks, and shared
profiles are rejected), and match `spec.agents.qoder.argv` in `aw.yaml`.

1. Before the terminal's first request, attach by PID and later update between
   idle requests (use `--instance INSTANCE_ID` when multiple instances exist):

```bash
aw connect --agent qoder --pid "$QODER_PID"
aw update --agent qoder
```

   This route supports `input.submit`, `tool.before`, and `tool.after`. Active
   requests, tools, or uncertain cleanup reject updates.

2. When the terminal is idle, detach cleanly (restores only AW-owned settings
   entries while keeping the terminal running):

```bash
aw disconnect --agent qoder --pid "$QODER_PID"
```

See [policy updates](../deployment/policy-updates.md) for revision checks and
interrupted-attachment recovery.

## Keep existing Hooks and scheduling

Qoder keeps loading user, project, and local settings unchanged; AW creates
session-scoped callback entries without editing those files.

1. To merge an extra JSON settings file you normally pass via `--settings`, pass
   `--native-settings`:

```bash
target/debug/aw run --config ./aw.yaml --agent qoder --native-settings ./qoder.settings.json
```

2. To force all matching synchronous Hook groups to run sequentially, set
   `spec.agents.qoder.qoder.sequential: true` (steps in one event share one AW
   budget).

Constraints:

- **No input-rewrite chains**: If an earlier command returns `updatedInput`, a
  later AW callback receiving changed input fails per its `on_error`.
- **Rejected flags and scopes**: AW rejects raw `--settings`,
  `--setting-sources`, `--headless-fast-hooks`, and conflicting settings rather
  than overriding disabled Hooks. Custom config roots, remote sessions,
  and worktree launches are unsupported. Pass short options separately, and
  launch from your intended working directory.
