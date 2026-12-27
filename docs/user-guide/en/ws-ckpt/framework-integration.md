# ws-ckpt Agent Integration

[中文版](../../zh/ws-ckpt/framework-integration.md)

Install the [service and CLI](installation.md) first. Keep the protected
workspace separate from the Agent startup directory and its parents. See
[workspace constraints](troubleshooting.md#important-notes).

## Automatic snapshots with AW

For Qoder launched through AW, the ws-ckpt Provider can take a snapshot on
`input.submit`, before Qoder handles the input. Follow the
[Provider archive guide](../../../../providers/ws-ckpt/README.md#install-the-provider-archive)
to install the Provider and launch Qoder with its template. Automatic snapshots
are off by default. Once Qoder discovers the bundled Skill, use it to bind
a workspace and enable automatic snapshots.

## Plugin Installation

For OpenClaw (>= 2026.4.24) or Hermes, register the plugin as the Agent user.

**Before installing on OpenClaw 2026.8.1 through 2026.9.3**, upgrade to
2026.9.4 or later, or set `workspace` in `~/.openclaw/ws-ckpt.json`
to a separate project directory that OpenClaw has never registered.
If you use `OPENCLAW_STATE_DIR`, put `ws-ckpt.json` there instead.
Automatic checkpoints cover the selected directory.

These versions do not support letting ws-ckpt take over an active workspace
that OpenClaw has already registered. On registration, the plugin can run
`ws-ckpt init` on the default `~/.openclaw/workspace` even before you enable
`autoCheckpoint`. Replacing the directory with a symlink changes its resolved
path and can block every Agent turn. Setting `workspace` explicitly to the
same directory has the same risk. Other supported versions keep the default
workspace setup and turn-end snapshots when `autoCheckpoint` is enabled.

If turns already fail with `workspace path alias points to a different current target`,
upgrade to OpenClaw 2026.9.4 or later and run `openclaw doctor --fix`.
Confirm the move only if the new target contains the same workspace.
Doctor cannot repair this mismatch on 2026.8.1 through 2026.9.3.

Install the ws-ckpt plugin for your Agent runtime:

```bash
# For OpenClaw
ws-ckpt plugin install --runtime openclaw

# For Hermes
ws-ckpt plugin install --runtime hermes

# Uninstall
ws-ckpt plugin uninstall --runtime openclaw
```

`plugin install` first runs a detect script to verify prerequisites (exit 2 = missing prerequisite, abort; exit 1 = not installed but installable, continue), then runs the install script. RPM scripts live under `/usr/share/anolisa/adapters/ws-ckpt/<runtime>/`; the default source-install prefix is `/usr/local`, giving `/usr/local/share/anolisa/adapters/ws-ckpt/<runtime>/`. Use `ws-ckpt plugin install` to select scripts through the CLI's discovery rules instead of hard-coding their paths.

For Hermes, each `plugins enable` or `plugins disable` call has a 30-second timeout, followed by up to 5 seconds before forced termination. If enabling fails or times out, installation retains the plugin link and warns you to run `hermes plugins enable ws-ckpt` manually once Hermes responds. If disabling fails or times out, uninstall warns and continues removing the local plugin, configuration entries, and skill. A running gateway may still need `hermes gateway restart` to apply the change. These limits apply to the Hermes CLI calls, not the whole installation or uninstall.

The OpenClaw plugin requires OpenClaw >= 2026.4.24. On versions from 2026.2.13 to <2026.4.24, turn-end auto-checkpoints are unavailable; installation exits non-zero before changing the plugin or configuration. Upgrade to 2026.4.24 or later, then reinstall. The config write safety minimum remains 2026.2.13 for uninstall. OpenClaw >= 2026.9.1 uses conditional config writes. Supported versions before 2026.9.1 use plain JSON writes only when the root config does not contain `$include`; otherwise installation stops before installing the plugin and requires an OpenClaw upgrade. An unparseable version, missing write capability, or failed allowlist update also aborts installation rather than leaving a partial integration. Uninstall remains best-effort: it removes local plugin files but warns and skips plugin unregister and allowlist cleanup when no safe config write is available.

For a ws-ckpt package managed by ANOLISA, `anolisa adapter enable ws-ckpt openclaw` also sets the conversation hook permission for end-of-turn auto-checkpoints.

The standalone installer grants conversation hook access through `openclaw config set plugins.entries.ws-ckpt.hooks.allowConversationAccess true`. Before restarting a running gateway, the installer checks that the CLI and daemon config paths resolve to the installation config; service environment fields are optional supplementary checks. Restarting may interrupt active Agent turns; install or update while idle. If no gateway is running, installation succeeds without a restart: authorization is saved for the next start using that config, and offline `--local` auto-checkpoints are ready. An active or unverified gateway whose restart target cannot be confirmed requires a manual restart of the matching instance; the error identifies the missing or mismatched field and configuration path.

If restart fails after authorization was saved, the installer checks the gateway state again. If the service has stopped or been removed and no gateway is listening, installation succeeds with the same next-start notice. Invalid configuration, health-check timeouts, or an unverified gateway state still cause a non-zero exit; the plugin remains enabled and the permission remains on disk. Restore the gateway service, then rerun `ws-ckpt plugin install --runtime openclaw` while idle with the same `OPENCLAW_STATE_DIR` and `OPENCLAW_CONFIG_PATH` settings. Reinstallation reads the saved permission and retries the restart.


After configuring the workspace, use the same OpenClaw profile to check tool
registration if your CLI supports runtime inspection. This loads the plugin
and can start workspace setup.

```bash
openclaw plugins inspect ws-ckpt --runtime --json
```

Check that `plugin.toolNames` lists all seven `ws-ckpt-*` tools, including
`ws-ckpt-status`. A plugin can report `loaded` even when tool registration
fails. If the diagnostics mention `contracts.tools`, check that the installed
`openclaw.plugin.json` declares the tools. Changing the allowlist alone
cannot supply a missing declaration.

## Natural Language Usage (Agent-Driven)

When the ws-ckpt skill is installed, Agents can use checkpoints via natural language:

| Intent | Example Phrases |
|--------|-----------------|
| Create checkpoint | "Save the workspace", "Take a snapshot before I start" |
| Rollback | "Undo all changes", "Go back to the last good state" |
| List checkpoints | "Show all saved states", "List my checkpoints" |
| Diff | "What changed since the last save?" |

OpenClaw checkpoints and Hermes automatic checkpoints require the
ws-ckpt CLI 0.8.0 or later. After upgrading, restart the agent to refresh
the cached version check. If the workspace is empty, the plugin reports
the reason for skipping the checkpoint. If the outcome is unknown after
a lost reply, the snapshot may already exist. Hermes includes the requested
snapshot ID in the warning. Check for that ID with
`ws-ckpt list -w <workspace>` before retrying. OpenClaw only adds
confirmed snapshots to its workspace cache.

If OpenClaw blocks a restored workspace, follow
[the version-specific recovery guidance](troubleshooting.md#rolling-back-an-openclaw-workspace-can-trigger-a-safety-block).


## Plugin Configuration

### OpenClaw Plugin Configuration

```json
// ~/.openclaw/ws-ckpt.json
{
  "autoCheckpoint": true,
  "workspace": "/home/user/projects/my-project"
}
```

When setting the default `workspace` with `ws-ckpt-config` in OpenClaw or
Hermes, enter an absolute path or an exact registered workspace ID. If the
value is invalid, the tool reports an error and keeps the current workspace
and scheduled checkpoints.
Before using the default `~/.openclaw/workspace`, check the
[OpenClaw version restrictions](#plugin-installation).

If a workspace update saves the new target and reports a setup warning,
the configuration shows the new target. Until that workspace is ready,
checkpoint, rollback, rollback preview, and snapshot deletion return an error
when no workspace is specified. The plugin skips automatic checkpoints.
Operations with an explicit `workspace` still use the specified target.
While workspace setup is in progress or has failed, `ws-ckpt-list`,
`ws-ckpt-diff`, and `ws-ckpt-status` also report that the configured default
workspace is not ready. If plugin registration or environment checks fail,
these tools report that the plugin is unavailable.

After fixing the reported problem, ask the Agent from a session outside the
target directory to set the default workspace to the same path or ID again.
For example, say “Set the default workspace to `/projects/b` again.”
The Agent retries setup, and default operations resume once it succeeds.

When automatic checkpoints are enabled and the default workspace is ready,
OpenClaw looks up the configured workspace ID at the end of every turn, even
without pending rollback suppression. If the lookup fails, OpenClaw logs the
error and skips that turn's checkpoint.

When OpenClaw or Hermes synchronizes the `cronSchedules` setting, it manages entries that use the generated snapshot ID, message, and cron metadata. You can keep a separate nightly checkpoint for the same workspace by giving that job its own snapshot ID or message.

For scheduled checkpoints, both plugins apply the same selector rule as the
CLI's `-w`: only the generated workspace ID format (`ws-` plus six lowercase
hex digits, optionally with a collision suffix such as `-2`, for example
`ws-abc123` or `ws-abc123-2`) is kept as an ID. Any other bare name, including
`ws-project`, is a relative directory path.
For an existing configuration with a relative workspace path such as `project`
or `./project`, both plugins save an absolute path based on the Agent's working
directory at sync time. The job
keeps that target when cron runs from another directory. The next sync
replaces old generated entries that used the same relative spelling.
If resolving the workspace or launcher requires a working directory whose
path is not valid UTF-8, sync leaves the crontab unchanged. Start the Agent
from a directory with a valid UTF-8 path and sync again.
If you launch the Agent from different directories, use an absolute path
or a registered workspace ID for a stable schedule. Remove the old schedule
from its original directory before changing the launch directory.

Scheduled checkpoints support workspace paths that contain `%`. A path with a
literal backslash immediately before `%` (for example `/data/a\%b`) is a
permanent limitation: cron consumes backslashes in front of `%`, so no
crontab line can pass that path to `ws-ckpt` unchanged. Adding or setting
schedules for such a workspace fails, and retrying does not help; rename the
directory or choose a path without a backslash before `%`. Removing schedules
still works: setting `cronSchedules` to an empty list or migrating to another
workspace deletes the entries the plugin generated for that path and keeps
other crontab lines. To clean up by hand, run `crontab -e` and delete the
`ws-ckpt checkpoint -w` lines for that path; crontab shows the backslash before
`%` doubled (`-w '/data/a\\%b'`).

### Hermes Plugin Configuration

Within one Hermes process, overlapping `ws-ckpt-config` updates run in
sequence. Two concurrent additions to `cronSchedules` keep both entries.
Session startup uses the same ordering, so it cannot reinstall a job
after a successful removal.

Hermes resolves `ws-ckpt` from the Agent's `PATH` when synchronizing
schedules and saves the absolute executable path in crontab. For a custom
installation prefix, add its `bin` directory to that `PATH` first. If the CLI
is unavailable, synchronization fails and retains the existing crontab;
removing schedules does not require the binary to remain installed.

```bash
hermes config set plugins.ws-ckpt.workspace /home/user/projects/my-project
```

### Automatic checkpoints after rollback

A successful, non-preview plugin rollback suppresses the next turn-end
checkpoint only for the workspace that was restored. For example, rolling
back an explicit workspace B leaves the configured workspace A's automatic
checkpoint enabled. If you change the workspace before the hook runs, the
suppression applies only when the hook actually targets a restored workspace.
The matching turn-end hook clears pending suppression, even if automatic
checkpoints are disabled or the plugin is unavailable. Preview and failed
rollbacks do not arm suppression.

OpenClaw binds the rollback tool to the host's `sessionKey`, and also to
`sessionId` when the tool factory supplies it. Another session's `agent_end`
cannot consume that state. OpenClaw 2026.2.13 omits `sessionId` from tool factories,
so its compatibility path uses `sessionKey` alone; it cannot distinguish resets
that reuse that key. Newer contexts with `sessionId` distinguish those conversation
instances. If the host supplies no `sessionKey`, rollback remains available but
does not arm suppression, and an unidentified hook cannot clear another session's
state. Tool factories do not supply `runId`, so this does not distinguish
concurrent runs within one session. Pending state stays in memory until its
matching turn ends or the plugin process exits.

Hermes binds the rollback tool to the `session_id` that the host passes to tool
handlers and to `on_session_end`. Another session's turn end cannot consume that
state, and a turn end without `session_id` cannot clear another session's state.
Hermes forwards `session_id` to tool handlers from 2026.6.19; on earlier
versions, rollback remains available but does not arm suppression, so the next
turn-end checkpoint is created normally. Pending state stays in memory until
its session's next turn ends or the plugin process exits.

You can address a rollback by workspace ID or registered path. A bare selector
(with no path separator, except `.` and `..`) is resolved through
`ws-ckpt status -w <selector> --format json` before a non-preview rollback.
If that lookup fails, the plugin skips the rollback. Check daemon status or
use the registered absolute path.

With automatic checkpoints enabled, Hermes checks the workspace at session
start and each turn end, resolving bare IDs as IDs. If no workspace is configured,
lookup fails, or the current directory is inside the workspace, Hermes logs the
reason and skips that snapshot. The next hook rechecks; snapshots resume when
checks pass, without a restart. View skip reasons in the CLI terminal or Gateway logs.

Using a registered path bypasses workspace ID lookups. The lookup and the operation
are separate daemon requests. A workspace can be unregistered or
re-registered between them.

For path addressing, use the workspace's registered path, including its final
symlink, rather than the live snapshot directory behind that link.
Parent-directory aliases and equivalent path spellings still identify the same
registration.

### Hermes snapshot list pagination

For a large history, call the existing `ws-ckpt-list` tool with a bounded first
page, then request another page only when needed:

```json
{"limit":20}
```

A successful page is a JSON string containing
`{"success":true,"snapshots":[...],"next_cursor":"..."}`. Copy the returned cursor
unchanged into the next call:

```json
{"limit":20,"cursor":"<next_cursor>"}
```

Only `next_cursor:null` means completion. A short or empty page can still have a
continuation cursor. Keep the configured workspace unchanged between calls.
`limit` must be an integer from 1 to 10000; booleans, fractional values, strings,
and explicit null are invalid. `cursor` must be a non-empty string; explicit null
is invalid. Supplying only a cursor uses the CLI default limit of 1000.

List newest snapshots first by adding `"reverse":true`. Repeat the same value on
every continuation request; the cursor is bound to that direction, so omitting or
changing it returns a CLI error rather than silently switching order:

```json
{"limit":2,"reverse":true}
{"limit":2,"cursor":"<next_cursor>","reverse":true}
```

`reverse` must be a boolean. Omitting it or passing `false` preserves oldest-first
order. With neither `limit` nor `cursor`, the response remains the complete table,
including when `reverse` is supplied.

Without `limit` or `cursor`, `{}` preserves the complete table and the existing
`{"success":true,"output":"..."}` response. Explicit pagination performs one CLI
call and returns `snapshots` and `next_cursor`, with no `output` wrapper or
automatic traversal. It requires a pagination-capable CLI and matching daemon;
no minimum release version is asserted here. Missing CLI, unsupported flags,
invalid or cross-workspace cursors, daemon failures, timeouts, and malformed
page output return `{"success":false,"error":"..."}` without retrying a full list.

Each snapshot object is preserved, including nested `meta`, unknown fields,
`detail:"summary"`, and `omitted_fields`. Omitted fields remain absent. Additional
CLI envelope fields such as `elapsed_secs` are ignored. The count limit does not
override the daemon byte budget: summaries and short pages remain possible.
Pages follow the snapshot listing's ascending order and weak consistency; they
are not a frozen view while snapshots are created or deleted. This option changes neither checkpoint/rollback state
nor plugin configuration. OpenClaw's list tool is unchanged.

For CLI pagination, see [Listing large snapshot histories](cli-reference.md#listing-large-snapshot-histories).

[Back to the quick start](index.md)
