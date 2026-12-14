# Workspace Checkpoints (ws-ckpt)

ws-ckpt provides copy-on-write workspace checkpoint and rollback for AI Agents. It uses filesystem COW (Copy-on-Write) snapshots to support safe experimentation and recovery; operation latency depends on the filesystem, workload, and host environment.

---

## Overview

When AI Agents modify code, configurations, or data files, mistakes can be costly. ws-ckpt allows Agents (and users) to:

- Create COW snapshots before risky operations
- Roll back to a previous checkpoint when needed
- Compare differences between checkpoints
- Auto-checkpoint via plugin integration

---

## Prerequisites

- Linux (x86_64 or aarch64)
- btrfs filesystem on the workspace volume (for native COW snapshots), or any filesystem (ws-ckpt will create a btrfs loop image automatically)
- Agent runtime: OpenClaw (>= 2026.4.24) or Hermes (for plugin mode)

---

## Installation

### Option 1: anolisa CLI (recommended)

```bash
sudo anolisa --install-mode system install ws-ckpt
```

### Option 2: YUM (Alinux, requires ANOLISA YUM repo)

```bash
sudo yum install ws-ckpt
```

| RPM | Contents |
|---|---|
| `ws-ckpt` | Compatibility aggregate: exact version/release dependencies on all three packages below |
| `ws-ckpt-core` | CLI, daemon, configuration, service unit and lifecycle, license, and documentation |
| `ws-ckpt-plugins` | OpenClaw/Hermes bundles and detection, registration, and removal scripts; requires matching core |
| `ws-ckpt-skills` | Bundled checkpoint skill; requires matching core |

Select `sudo yum install ws-ckpt-core` for the service and CLI alone; add
plugins or skills when needed. Core installation enables/restarts the service;
check `systemctl status ws-ckpt.service`. Register host plugins separately as
the Agent user. Install or upgrade local RPMs as one matching version/release
set with `yum install /absolute/path/to/matching-rpms/*.rpm`.

### Option 3: Source build (developers)

From the repository root on Linux:

```bash
make -C src/ws-ckpt build
```

The executable is `src/ws-ckpt/src/target/release/ws-ckpt`. To install it
system-wide after building:

```bash
sudo make -C src/ws-ckpt install
```

---

## Plugin Installation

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

`plugin install` first runs a detect script to verify prerequisites (exit 2 = missing prerequisite, abort; exit 1 = not installed but installable, continue), then runs the install script. Scripts live under `/usr/share/anolisa/adapters/ws-ckpt/<runtime>/`.

For Hermes, each `plugins enable` or `plugins disable` call has a 30-second timeout, followed by up to 5 seconds before forced termination. If enabling fails or times out, installation retains the plugin link and warns you to run `hermes plugins enable ws-ckpt` manually once Hermes responds. If disabling fails or times out, uninstall warns and continues removing the local plugin, configuration entries, and skill. A running gateway may still need `hermes gateway restart` to apply the change. These limits apply to the Hermes CLI calls, not the whole installation or uninstall.

The OpenClaw plugin requires OpenClaw >= 2026.4.24. On versions from 2026.2.13 to <2026.4.24, turn-end auto-checkpoints are unavailable; installation exits non-zero before changing the plugin or configuration. Upgrade to 2026.4.24 or later, then reinstall. The config write safety minimum remains 2026.2.13 for uninstall. OpenClaw >= 2026.9.1 uses conditional config writes. Supported versions before 2026.9.1 use plain JSON writes only when the root config does not contain `$include`; otherwise installation stops before installing the plugin and requires an OpenClaw upgrade. An unparseable version, missing write capability, or failed allowlist update also aborts installation rather than leaving a partial integration. Uninstall remains best-effort: it removes local plugin files but warns and skips plugin unregister and allowlist cleanup when no safe config write is available.

For a ws-ckpt package managed by ANOLISA, `anolisa adapter enable ws-ckpt openclaw` also sets the conversation hook permission for end-of-turn auto-checkpoints.

The standalone installer grants conversation hook access through `openclaw config set plugins.entries.ws-ckpt.hooks.allowConversationAccess true`. Before restarting a running gateway, the installer checks that the CLI and daemon config paths resolve to the installation config; service environment fields are optional supplementary checks. Restarting may interrupt active Agent turns; install or update while idle. If no gateway is running, installation succeeds without a restart: authorization is saved for the next start using that config, and offline `--local` auto-checkpoints are ready. An active or unverified gateway whose restart target cannot be confirmed requires a manual restart of the matching instance; the error identifies the missing or mismatched field and configuration path.

If restart fails after authorization was saved, the installer checks the gateway state again. If the service has stopped or been removed and no gateway is listening, installation succeeds with the same next-start notice. Invalid configuration, health-check timeouts, or an unverified gateway state still cause a non-zero exit; the plugin remains enabled and the permission remains on disk. Restore the gateway service, then rerun `ws-ckpt plugin install --runtime openclaw` while idle with the same `OPENCLAW_STATE_DIR` and `OPENCLAW_CONFIG_PATH` settings. Reinstallation reads the saved permission and retries the restart.

---

## CLI Commands

| Command | Description |
|---------|-------------|
| `ws-ckpt init -w <workspace>` | Initialize a workspace for checkpointing |
| `ws-ckpt checkpoint -w <workspace> [-s <snapshot-id>] [-m <message>] [--metadata <json>]` | Create a new checkpoint. Omit `-s` to generate the snapshot ID automatically. |
| `ws-ckpt rollback -w <workspace> -s <snapshot> [--preview] [--json]` | Restore a workspace to a checkpoint, optionally using JSON output |
| `ws-ckpt rollback -w <workspace> -n <num-ancestors> [--json]` | Rollback N ancestors |
| `ws-ckpt list [-w <workspace>] [--orphans] [--format table\|json] [--limit N] [--cursor TOKEN]` | List checkpoints; auto-page by default |
| `ws-ckpt diff -w <workspace> -f <from> [-t <to>] [--format text\|json]` | Show file changes; omit `-t` to compare with the current workspace |
| `ws-ckpt delete [-w <workspace>] -s <complete-id> [--force]` | Delete a specific checkpoint |
| `ws-ckpt status [-w <workspace>] [--format table\|json]` | Show current workspace status |
| `ws-ckpt cleanup -w <workspace> [--keep 20]` | Remove old checkpoints |
| `ws-ckpt config [-g \| -w <workspace>] [--enable-auto-cleanup] [--auto-cleanup-keep <N\|Nd>]` | View/edit configuration |
| `ws-ckpt plugin install --runtime openclaw\|hermes` | Install runtime plugin |
| `ws-ckpt plugin uninstall --runtime openclaw\|hermes` | Uninstall runtime plugin |
| `ws-ckpt recover (-w <workspace> \| --all) [--force]` | Restore a plain directory or an interrupted initialization backup |
| `ws-ckpt unregister -w <workspace> [--force]` | Remove a registration only when its live subvolume is missing; restore no data |
| `ws-ckpt reload` | Reload daemon configuration |
| `ws-ckpt daemon [--mount-path ...] [--socket ...] [--log-level ...]` | Start the daemon process |

From the workspace root, `ws-ckpt diff -w . -f snap-001` compares the snapshot
with the current files. From an immediate child directory, use `-w ..` for the
same workspace. Both selectors use the CLI process's physical working directory.
For a guarded check, pass the exact registered path, including any final workspace
symlink, to `ws-ckpt rollback --guarded --json --check -w <registered_path>`.

New checkpoint IDs must not contain control characters (such as newline or tab).
Existing snapshots with those IDs remain available for deletion, rollback and diff.
`list` table output escapes control characters and backslashes in snapshot IDs,
workspace paths and messages; JSON retains the original field values using JSON
escaping. The `status` table and command receipts also escape control characters
and backslashes in displayed workspace paths and IDs.

### Listing large snapshot histories

`list` uses byte-bounded cursor pages internally. With neither `--limit` nor
`--cursor`, the CLI follows every cursor and preserves the original output
contract: JSON is one array and table output is one complete listing. If a later
page fails, JSON emits no partial array and exits non-zero.

Use `--limit` or `--cursor` to request exactly one page:

```bash
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --format json
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --cursor '<next_cursor>' --format json
ws-ckpt status -w /home/user/projects/my-project --format json
```

`--orphans` uses the same pagination and restricts results to recovered orphan
snapshots. Keep this filter unchanged when continuing a cursor.

Explicit-page JSON is an object with `snapshots` and `next_cursor`. Pages sort
oldest first by `(created_at, workspace_id, snapshot_id)`. A cursor is opaque,
versioned, scoped to the original workspace query, and carries the first page's
upper bound, the maximum key observed on the first page (not the current time).
Inserts newer than that bound do not appear; inserts within the
bound and deletions can still affect later pages. For a mutation-free,
point-in-time listing, pause checkpoint and cleanup operations during the scan.

The daemon seeks past the cursor in an in-memory ordered index for each queried
workspace instead of rescanning every snapshot on each page. The order is rebuilt
at startup and maintained as snapshots change; it uses additional memory
proportional to the number of snapshots. Orphan-only queries may still inspect
non-orphan keys within the remaining range. Listing does not read snapshot file
contents, and no fixed latency is guaranteed. Pages target about 1 MiB and never
exceed the 16 MiB IPC frame limit.
If one entry's optional `message` or `metadata` would exceed that limit, the
entry is returned as `detail: "summary"` with `omitted_fields`. Its retained
`created_at`, `pinned`, and `missing` fields stay under `meta`, as in full entries;
omitted fields are absent, not null. It remains addressable by snapshot ID. Use `status` for counts and health probes rather
than enumerating snapshots. `cleanup --keep N` can reduce an existing history,
but deletes old unpinned snapshots. Pagination requires an updated daemon;
legacy unpaged requests remain compatible.

### Examples

```bash
# Initialize a workspace
ws-ckpt init -w /home/user/projects/my-project

# Create a checkpoint
ws-ckpt checkpoint -w /home/user/projects/my-project -s snap-001 -m "before refactor"

# List checkpoints
ws-ckpt list -w /home/user/projects/my-project

# Diff between two snapshots
ws-ckpt diff -w /home/user/projects/my-project -f snap-001 -t snap-002

# Rollback to a specific checkpoint
ws-ckpt rollback -w /home/user/projects/my-project -s snap-001

# Preview rollback without applying
ws-ckpt rollback -w /home/user/projects/my-project -s snap-001 --preview

# Preview rollback with JSON output
ws-ckpt rollback -w /home/user/projects/my-project -s snap-001 --preview --json

# Cleanup old checkpoints, keep last 20
ws-ckpt cleanup -w /home/user/projects/my-project --keep 20

# Enable auto-cleanup for workspace
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d
```

If the daemon returns an unexpected reply, the text rollback preview exits
nonzero and reports the error on stderr.

### Rollback JSON output

`ws-ckpt rollback --json` writes one JSON object to stdout. It still executes
the rollback unless you pass `--preview`. A successful rollback reports the
workspace ID and the full ID of the restored snapshot.

```json
{
  "elapsed_secs": 0.012,
  "schema": "ws-ckpt.rollback.v1",
  "snapshot_id": "snap-001",
  "status": "succeeded",
  "workspace": "ws-abc123"
}
```

With `--preview`, the result has `status: "preview"`, `snapshot_id`, and
file-level `changes`. A failed execution exits nonzero. The JSON distinguishes
`known_no_effect` from `unknown` and includes a `code` and `message`.

Use `rollback --guarded --json` when an integration needs to confirm the exact
snapshot and the preview before executing. With `--check -w <registered_path>`,
the CLI checks daemon compatibility for that workspace and reports
`status: "compatible"` on success. A guarded `--preview` takes a registered
workspace path and full snapshot ID and also returns `ws_id`,
`registered_path`, `generation`, and `diff_digest`. Guarded execution reads
`ws_id`, `generation`, `diff_digest`, `operation_id`, and `operation_digest`
from a JSON object on stdin. Query the durable result with
`--result -w <ws_id>` and the same stdin JSON. The result has
`status: "result"` and an `evidence` field, which may be `null`.
A `null` evidence does not prove that the rollback never ran. Each
workspace keeps at most 256 rollback receipts; when a new guarded rollback
needs room, the daemon drops a successful receipt whose resulting
generation is no longer live, so an old, superseded rollback can later read
as `null`. Replaying that original request is rejected with
`GenerationMismatch`, which does not reveal its outcome either. Started and
Unknown receipts are never dropped; when only they and the receipt for the
live generation remain, a new guarded rollback is rejected with
`EvidenceCapacityReached`. See "Retention and durability" in
`src/ws-ckpt/docs/design/guarded-checkpoint-v2.md`.

### Snapshot recovery after an interrupted cleanup

After restart, the daemon removes missing ordinary, unpinned snapshot records
and repairs their parent/child links. Pinned snapshots and guarded evidence
remain marked unavailable; `list` shows the missing marker and `diff` returns
`SnapshotNotFound`. A `delete` whose subvolume is already absent also returns
`SnapshotNotFound`, removes the ordinary record, and retains guarded evidence.
Pinned records still require `--force`.

Snapshot directories absent from the index are registered as **pinned recovered
orphans**. Their original protection state, message, metadata, creation time and
ancestry are unknown: the displayed timestamp is the recovery time, not the
original creation time. Count/Age cleanup excludes them, including after new
checkpoints and restarts. A retained guarded receipt prevents adopting an
unverified orphan under that ID.

Query recovered orphans separately from ordinary pinned snapshots, then delete
only the ones you have confirmed are no longer needed:

```bash
ws-ckpt list -w "/path/to/workspace" --orphans --format json
ws-ckpt delete -w "/path/to/workspace" -s "complete-snapshot-id" --force
```

Omit `-w` to query recovered orphans across all workspaces. JSON includes the
complete `id`, `workspace`, and `meta.pinned`; table output also shows protection.
Recovered orphans continue to occupy disk space until explicitly deleted.

**Delete accepts complete IDs only**, with or without `-w`; short prefixes are
rejected even with `--force`. If the complete ID exists in multiple workspaces,
specify `-w`. Other commands retain their existing prefix behavior. Upgrade the
CLI and daemon together for `--orphans` and exact deletion semantics.

Recovery reconciles completed deletions; it does not resume the interrupted
cleanup's remaining plan. Run `cleanup` again to finish ordinary retention.

### Recovering interrupted initialization and stale registrations

Recovery confirmation comes from the daemon: aliases, parent symlinks and `..`
resolve to the same registered workspace. The prompt shows its registered path
and the number of snapshot directories that recovery will delete, including
snapshots absent from the index. Execution uses that resolved workspace ID and
rechecks the target and deletion set; if either changed, run the command again
and confirm the new preview. `--force` skips the interactive prompt but still
uses this preview and revalidation. Update the CLI and daemon together; an older
daemon that does not support recovery preview cannot execute this CLI flow.

Normally, `recover` copies a registered workspace into a plain directory, then
removes its managed subvolume and snapshots. While lookup resolves CLI path
aliases, recovery itself requires the registered workspace's parent path to
consist of real directories without symlink components and to remain unchanged
while files are copied and published; if a registered parent component is a
symlink or the parent directory changes during recovery, `recover` fails closed
without writing through the symlink or deleting the managed subvolume and
snapshots. If the files are restored but the
daemon cannot save the updated registration, the command exits with an error
and retains the index. Fix the state directory write error, then run
`ws-ckpt unregister -w <workspace>` to finish removing the registration.

When `init` copies a workspace to the loop or cross-disk backend, and when
`recover` copies it back, sparse files such as disk images can keep their small
disk footprint on a destination that supports holes. Long runs of allocated
zero bytes can also become holes. If an application relies on preallocated
space, check the copy's allocated size before resuming writes.

After interrupted initialization, choose the action that matches the remaining state:

| State | Action |
|-------|--------|
| Only `<workspace>.pre-init-bak` remains, with no historical subvolume | Run `init` again; it restores the backup before initializing. The original path must be missing, an empty directory, or a symlink. |
| The workspace is unregistered, with both backup and migrated subvolume present | Run `recover -w <workspace>` to restore the complete backup. Potentially partial or newer subvolumes and snapshots remain, and their locations are reported for inspection. You can then run `init` again. |
| The workspace is registered but its live subvolume is missing | `recover` reports the missing source. Run `unregister -w <workspace>` to remove the stale registration while retaining recovery material. |

Backup restoration refuses to overwrite a non-empty directory or a regular file.
Inspect and move any conflicting data first. A `.pre-init-bak` left after a
registered workspace is recovered moves to `.pre-init-bak.recovered` (with a
numeric suffix if occupied). Its contents are retained and the location is
reported, so it does not block the next `init`. Archive failures report the
backup location and require inspecting and moving it before reinitialization.
`recover --all` processes registered workspaces only; address an unregistered,
interrupted initialization by its original workspace path.

```bash
ws-ckpt recover -w /path/to/workspace --force
```

`unregister` accepts a registered path or workspace ID and refuses to run while
the live subvolume exists. It restores no data and deletes neither snapshots nor
`.pre-init-bak`. The old index moves to
`<state-dir>/indexes/<ws_id>.unregistered` so a later initialization cannot inherit
its metadata; an occupied archive location is never overwritten. The command
lists existing retained locations for later manual recovery or cleanup.
If the daemon stops after archiving the index but before persisting the
unregistration, startup restores that index and its policy before loading the
still-registered workspace. It removes only
the managed symlink pointing to the missing subvolume, preserving other files or
directories at the original path. A later initialization allocates a fresh ID
when snapshots or an archived index still occupy the old ID.

```bash
ws-ckpt unregister -w /path/to/workspace --force
mkdir -p /path/to/workspace
ws-ckpt init -w /path/to/workspace
```

Both commands ask for confirmation by default. `--force` only skips that prompt;
it does not permit overwriting conflicting data or unregistering a workspace
whose live subvolume still exists.

### diff Output Markers

Text remains the default. Use JSON when consuming file changes programmatically:

```bash
ws-ckpt diff -w /home/user/projects/my-project -f snap-001 --format json
```

Successful JSON output is one object containing `changes` and `elapsed_secs`.
Each change retains the existing `path`, `change_type` (`Added`, `Modified`,
`Deleted`, or `Renamed`) and `detail` (string or `null`). An empty diff returns
`"changes": []`. Paths and rename details are JSON-escaped without altering their
values. This is a file change list, not a line-by-line content diff. The
comparison runs from `-f` to `-t`, or from `-f` to the current workspace when
`-t` is omitted. Failures exit non-zero with diagnostics on stderr and no
successful JSON on stdout; check the exit status before reading `changes`.

| Marker | Meaning | Color |
|--------|---------|-------|
| `+` | File/directory added | Green |
| `-` | File/directory deleted | Red |
| `M` | Content modified | Yellow |
| `R` | Renamed | Cyan |

> diff ships a smart resolver that maps btrfs low-level transient inode references (such as `o261-118-0`) to real file paths and dedupes multiple operations on the same file. Rollback previews (`rollback --preview`) use the same marker semantics.

---

## Service startup failures

If the daemon cannot bind its Unix socket, it exits with an error that
includes the socket path. Check that the configured path is short enough for
Unix sockets and that no directory occupies it. The packaged systemd service
can then restart the daemon according to its failure policy.

The systemd service waits 10 seconds before retrying after failure and allows four starts within five minutes (the initial start plus three retries). Once the limit is reached, automatic restarts stop. This counts all starts, without distinguishing recovery failures from configuration or environment errors. Failures that take long enough to span the counting window may continue to restart.

Inspect the cause with `sudo journalctl -u ws-ckpt -n 100 --no-pager`. After fixing the cause, run `sudo systemctl start ws-ckpt`. If startup is still rate-limited, run `sudo systemctl reset-failed ws-ckpt` to clear the start counter, then start the service again.

## Configuration

### Daemon Configuration

The daemon configuration file is located at `/etc/ws-ckpt/config.toml`. This is a system-level configuration for the ws-ckpt daemon process.

`backend.btrfs-loop.img_size` is an integer measured in GiB (1 GiB = 1024³
bytes), with a minimum of **5** and a default of **30** when omitted. This is a
configuration policy, not a universal btrfs safety guarantee. Initial creation
is still subject to the percentage cap and available host space. Image-size
changes take effect at the next daemon restart, not on reload.

On restart, if loop-image size reconciliation fails while the existing image
remains verified as mounted (for example, before unmounting during a shrink or
during an in-place resize), the daemon logs a warning and continues startup
with the current image size. If a shrink fails after unmounting the image, or
if the mount is missing or its mount state cannot be verified after a
reconciliation failure, bootstrap aborts instead of continuing on an unmounted
directory or an exposed underlying mount. Retain the existing image file,
inspect the logs and fix the reported cause (see
[Service startup failures](#service-startup-failures)), and then restart the
service.

An invalid file stops daemon startup; unrelated settings are not replaced with
defaults. CLI updates validate the complete updated configuration before
saving, so an invalid update leaves the file unchanged. To repair a legacy
out-of-range value without discarding other settings, for example:

```bash
ws-ckpt config -g --img-size 30
```

TOML syntax or field-type errors still require manual correction. If the daemon
is offline, a valid correction is saved but the CLI may exit non-zero because
it cannot verify the daemon's configuration. Fix all invalid fields before
restarting; choose an image size that fits the workspace and retained history.

There is no user-side global config file. Plugin-specific auto-checkpoint behavior is configured separately below.

### Storage backend selection

To use a particular native btrfs filesystem, edit `/etc/ws-ckpt/config.toml`:

```toml
[backend]
type = "btrfs-base"

[backend.btrfs-base]
btrfs_mount = "/data"
```

`btrfs_mount` is an absolute **mount point**, not a device or the data directory.
The mount must already exist, have an exact entry in `/proc/mounts`, use btrfs,
and be mounted read-write. The daemon checks the live filesystem and read-only
flags too. Data is stored in `/data/ws-ckpt-data`; do not set the option to that
child directory. A missing, unmounted, non-btrfs or read-only selection is an
error, even if another usable btrfs mount exists.

Backend type and location are selected separately:

- `[backend] type = "auto"` retains the backend type in
  `/var/lib/ws-ckpt/state.json`. An explicit `btrfs-base` or `btrfs-loop`
  overrides that type on restart.
- For BtrfsBase, an explicit `btrfs_mount` takes precedence over the mount
  derived from the persisted `data_root`. Detection is used only for a fresh
  backend selection without a BtrfsBase root to restore. A pin also selects
  BtrfsBase on a fresh `auto` install; it does not implicitly switch an existing
  BtrfsLoop installation while the type remains `auto`.
- Fresh detection chooses the first writable physical btrfs mount in kernel
  mount-table order, excluding loop devices. When several are available, the
  log lists all device/mount-point pairs and the choice, and recommends a pin.
  Detection uses one mount-table snapshot and the last exact entry for stacked mounts.
  Candidates that fail live validation are skipped in order; without any suitable
  candidate, a fresh `auto` install uses BtrfsLoop.

On restart, the recorded BtrfsBase mount must still be mounted at the same
path. Moving it elsewhere does not cause automatic discovery of its new
location. This policy identifies paths, not filesystem UUIDs or devices:
replacing the filesystem mounted at the same path is the operator's
responsibility. Legacy manifests that put the data directory in both path
fields remain supported through their `data_root`.

Changing a configured pin is an intentional root change and emits a warning;
it is not rejected as implicit drift. An explicit backend-type switch also
does not adopt data from the previous backend. In either case, previous
snapshots become invisible and startup reconciliation can prune unpinned
snapshot records from `/var/lib/ws-ckpt/indexes`. **Pointing back does not
recover pruned records**; their message, creation time and ancestry are lost.
Snapshot subvolumes still on the previous root reappear as pinned
[recovered orphans](#snapshot-recovery-after-an-interrupted-cleanup) that
auto-cleanup skips; review them with `ws-ckpt list --orphans` and delete them
explicitly. Stop the daemon and back up the manifest, indexes
and snapshot data before an intentional switch. This setting does not migrate
any data.

Upgrade the CLI and daemon from the same build together; the reload reply
contains the expanded backend configuration. Use `sudo systemctl restart ws-ckpt`
after upgrading or editing backend settings.
`ws-ckpt reload` warns about a changed mount pin and keeps the active root until
restart. `ws-ckpt daemon --mount-path` configures only BtrfsLoop; it does not
select a BtrfsBase filesystem. Malformed configuration or an unreadable
`state.json` stops startup instead of silently choosing a default backend.
Repair the configuration or restore the original mount/state before retrying;
removing the manifest starts a fresh selection and is not a recovery procedure.

### OpenClaw Plugin Configuration

```json
// ~/.openclaw/ws-ckpt.json
{
  "autoCheckpoint": true,
  "workspace": "/home/user/projects/my-project"
}
```

Set `workspace` to a path or a registered workspace ID.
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

When automatic checkpoints are enabled, Hermes resolves the configured workspace at session start and on each turn end. If the workspace is missing, cannot be resolved, or contains the current working directory, Hermes skips that snapshot and logs the reason. It treats a bare workspace ID as an ID throughout. On the next hook, Hermes checks again. Once the daemon can resolve the workspace and the current directory is outside it, snapshots resume without restarting Hermes.

The classic CLI can show the skip diagnostic in its terminal. Gateway users can inspect the gateway logs and use `ws-ckpt-config view` to check whether automatic checkpoints are enabled in the running process. An explicit `autoCheckpoint: false` stays disabled.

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

With neither key supplied, `{}` preserves the complete table and the existing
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

### CLI-Based Configuration

Configuration has two layers: **global** (`/etc/ws-ckpt/config.toml`, daemon-wide defaults) and **local** (per-workspace `policy.toml` overrides). Running `ws-ckpt config` without a scope prints a read-only overview; `-g` views/edits the global config; `-w` can only override `auto_cleanup` and `auto_cleanup_keep` — the remaining fields (interval / image / health check) are daemon-wide and can only be set via `-g`; `-w <workspace> --reset` removes the workspace override and falls back to the global config.

Setting `ws-ckpt config -g --health-check-interval 0` disables periodic health
diagnostics. The daemon still refreshes the advisory cache at the default
300-second interval and after workspace or global configuration changes. CLI
warnings are best effort: they are omitted until a
complete sample is available and if the last successful sample is over 600
seconds old.

```bash
# Enable auto-cleanup, keep checkpoints for 7 days
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d

# Global config
ws-ckpt config -g --enable-auto-cleanup --auto-cleanup-keep 20
```

The global config file is read by the daemon, so `config -g` does more than write it: after saving `/etc/ws-ckpt/config.toml` it asks the daemon to reload, then compares what the daemon actually loaded against what was written. On any mismatch the command lists each differing field and exits non-zero instead of reporting success. If the connection drops before the reply arrives, the local file has been saved. The command exits non-zero because the daemon’s settings could not be verified.

This matters most in a Kubernetes sidecar deployment, where the CLI (app container) and the daemon run in separate containers with separate filesystems. Mount `/etc/ws-ckpt` on a volume shared by both containers (an `emptyDir` is enough); otherwise every `config -g` setting silently stays at the daemon's built-in default. The bundled `k8s-sidecar-example.yaml` already wires this shared volume up.

---

## Important Notes

> **WARNING**: The workspace path configured for ws-ckpt must NOT be:
> - The root path (`/`)
> - Inside the daemon's mount_path
> - An active mount point (see below)
> - The Agent startup directory or any parent directory (validated at plugin level)
>
> These constraints are enforced by the daemon. Attempts to use invalid paths will be rejected.

### The workspace root cannot be a mount point

Initializing a workspace moves the original directory aside as a backup, and
`rename(2)` fails with `EBUSY` on a directory that is itself a mount point. Any
filesystem type is affected, not just FUSE.

The common case is an in-place SkillFS mount, where the source and the mountpoint
are the same directory. Unmount it first:

```bash
skillfs stop /path/to/workspace      # in-place SkillFS mount
fusermount3 -u /path/to/workspace    # any other FUSE mount
```

This applies to `init` and to the first `checkpoint` on an unmanaged path, which
auto-initializes. Once a workspace is initialized, later `checkpoint`, `rollback`,
`list`, and `diff` operations are unaffected.

Only the workspace root itself is rejected. A mount nested *inside* the workspace
does not block `init`, but the outcome is rarely what you want: the mount stays
attached to the backup directory that `init` moves aside, while the new workspace
receives a plain copy of the mount's contents — subsequent writes land in the
copy, not on the mounted filesystem, and the two silently diverge. Unmount nested
mounts before initializing, or keep mount points outside the workspace tree.

### Rolling back an OpenClaw workspace can trigger a safety block

OpenClaw records workspace setup state outside the workspace itself. Restoring
an older snapshot can therefore make the workspace contents disagree with
recent OpenClaw state, causing OpenClaw to stop instead of reseeding files:

```
WorkspaceVanishedError: OpenClaw workspace appears to have disappeared ...
Refusing to reseed BOOTSTRAP.md over a recently attested workspace.
```

After a successful agent conversation, consider immediately creating and
recording a baseline checkpoint:

```bash
ws-ckpt checkpoint -w /path/to/workspace
```

Prefer that checkpoint, or a later checkpoint already verified with the agent,
over snapshots from before the first successful conversation. OpenClaw's check
combines workspace contents with version-specific setup state. The presence of
any one file, including BOOTSTRAP.md, is not by itself proof that a snapshot
will be accepted. After recovery, run the OpenClaw agent that uses the restored
workspace and confirm that `WorkspaceVanishedError` no longer occurs. Treat
later provider, credential, or runtime errors separately.

The recovery steps below are limited to the releases reproduced here. For other
OpenClaw versions, use the recovery guidance shipped with that release rather
than extrapolating from an adjacent version.

- OpenClaw 2026.7.1 (file-backed attestation) — remove
  this workspace's attestation files. First obtain the exact effective home and
  state directory used by the agent process from its invocation, service, or
  deployment configuration. Do not infer them from the recovery shell's
  `$HOME` or by scanning `.openclaw*` directories. For example, an agent
  started with `OPENCLAW_HOME=/srv/oc openclaw --profile team ...` normally
  uses `/srv/oc` and `/srv/oc/.openclaw-team`; an explicit
  `OPENCLAW_STATE_DIR` takes precedence.

  The command prompts for those exact absolute paths, examines only the three
  locations checked by the verified release, removes files carrying OpenClaw's
  attestation marker, and fails if it removes no valid record:

  ```bash
  IFS= read -r -p 'Workspace path used by the agent: ' WS
  IFS= read -r -p 'Effective OpenClaw home: ' OC_HOME
  IFS= read -r -p 'Effective OpenClaw state directory: ' OC_STATE_DIR
  node - "$WS" "$OC_HOME" "$OC_STATE_DIR" <<'NODE'
  const crypto = require("crypto");
  const fs = require("fs");
  const path = require("path");

  const HEADER = "openclaw-workspace-attestation:v1\n";
  const MAX_BYTES = 2048;
  const [workspaceInput, homeInput, stateDirInput] = process.argv.slice(2);
  const inputs = [workspaceInput, homeInput, stateDirInput];
  if (inputs.some((value) => !value || !path.isAbsolute(value))) {
    console.error("Workspace, effective home, and state directory must be absolute paths.");
    process.exit(1);
  }

  const workspace = path.resolve(workspaceInput);
  const home = path.resolve(homeInput);
  const stateDir = path.resolve(stateDirInput);
  const hash = crypto.createHash("sha256").update(workspace).digest("hex");
  const targets = [...new Set([
    path.join(stateDir, "workspace-attestations", `${hash}.attested`),
    path.join(home, ".clawdbot", "workspace-attestations", `${hash}.attested`),
    `${workspace}.attested`,
  ])];

  let removed = 0;
  let failed = false;
  for (const target of targets) {
    let stat;
    try {
      stat = fs.lstatSync(target);
    } catch (error) {
      if (error.code === "ENOENT") {
        console.log(`not present: ${target}`);
      } else {
        failed = true;
        console.error(`FAILED: ${target} (${error.message})`);
      }
      continue;
    }

    if (!stat.isFile() || stat.size > MAX_BYTES) {
      console.log(`skipped: ${target} (not an OpenClaw attestation file)`);
      continue;
    }

    let content;
    try {
      content = fs.readFileSync(target, "utf8");
    } catch (error) {
      failed = true;
      console.error(`FAILED: ${target} (${error.message})`);
      continue;
    }
    if (!content.startsWith(HEADER)) {
      console.log(`skipped: ${target} (not an OpenClaw attestation file)`);
      continue;
    }

    try {
      fs.unlinkSync(target);
      removed += 1;
      console.log(`removed: ${target}`);
    } catch (error) {
      failed = true;
      console.error(`FAILED: ${target} (${error.message})`);
    }
  }
  if (failed || removed === 0) {
    if (removed === 0) {
      console.error("No valid attestation record was removed; verify all three input paths.");
    }
    process.exit(1);
  }
  NODE
  ```

  Run the OpenClaw agent that uses the restored workspace. If it is still
  blocked, verify the three inputs instead of deleting additional state
  directories.

- OpenClaw 2026.8.1 (SQLite-backed attestation) — do not edit the SQLite
  database or depend on its private schema. Roll back to a checkpoint created
  after a successful agent conversation, then retry the agent:

  ```bash
  ws-ckpt rollback -w /path/to/workspace -s <known-good-snapshot-id>
  ```

  If no known-good checkpoint exists, there is currently no non-destructive
  command that immediately clears only this workspace's block. The error also
  mentions `openclaw reset --scope full`, but that removes every agent
  workspace and the complete OpenClaw state directory, including credentials,
  sessions, and installed plugins, so it is not recommended for this recovery.

---

## Natural Language Usage (Agent-Driven)

When the ws-ckpt skill is installed, Agents can use checkpoints via natural language:

| Intent | Example Phrases |
|--------|-----------------|
| Create checkpoint | "Save the workspace", "Take a snapshot before I start" |
| Rollback | "Undo all changes", "Go back to the last good state" |
| List checkpoints | "Show all saved states", "List my checkpoints" |
| Diff | "What changed since the last save?" |

---

## FAQ

**Q: What happens if my filesystem is not btrfs?**
A: ws-ckpt creates a btrfs loop image on the host filesystem and loop-mounts it, providing full COW snapshot functionality regardless of the underlying filesystem type.

**Q: Can I use ws-ckpt with multiple workspaces?**
A: Yes. Use `-w` flag with each command to specify the workspace, or configure multiple workspaces via plugins.

**Q: How much disk space do checkpoints use?**
A: With btrfs COW, only changed blocks are stored. Typical overhead is <5% of workspace size per checkpoint.
