# ws-ckpt Recovery and Troubleshooting

[中文版](../../zh/ws-ckpt/troubleshooting.md)

Use this page when startup fails, an operation was interrupted, or a restored
workspace is blocked by its Agent runtime. For normal command usage, see the
[CLI reference](cli-reference.md); for first use, return to the [quick start](index.md).

## Service startup failures

If the daemon cannot bind its Unix socket, it exits with an error that
includes the socket path. Check that the configured path is short enough for
Unix sockets and that no directory occupies it. The packaged systemd service
can then restart the daemon according to its failure policy.

The systemd service waits 10 seconds before retrying after failure and allows four starts within five minutes (the initial start plus three retries). Once the limit is reached, automatic restarts stop. This counts all starts, without distinguishing recovery failures from configuration or environment errors. Failures that take long enough to span the counting window may continue to restart.

Inspect the cause with `sudo journalctl -u ws-ckpt -n 100 --no-pager`. After fixing the cause, run `sudo systemctl start ws-ckpt`. If startup is still rate-limited, run `sudo systemctl reset-failed ws-ckpt` to clear the start counter, then start the service again.

For invalid configuration or storage selection, see [Configuration](configuration.md).

### Startup warning: workspace entry exists in an abnormal state

On startup, the daemon recreates a workspace symlink only when the registered
path is missing (`ENOENT`) under a real, non-symlink parent directory. If an
entry already exists in an unexpected state (a broken or mismatched symlink, a
regular file, or a directory), the daemon preserves the on-disk entry untouched
and logs one of the following warnings:

```text
workspace entry "<workspace>" (<ws_id>) exists in an abnormal state (<reason>); preserving on-disk entry untouched.
workspace entry "<workspace>" (<ws_id>) already exists in an abnormal state; preserving on-disk entry untouched.
```

While the entry remains abnormal, the workspace stays detached (targeted
`status`, `checkpoint`, and `rollback` requests are refused; its write watcher
may also fail to arm, though a replacement directory can still attach a watcher
and leave `workspaces_without_watcher` empty). Follow the steps below using the
workspace path, `<ws_id>`, and expected live subvolume path printed in the
warning log:

1. Inspect the startup warning, the current on-disk entry, and the expected
   live subvolume target:

   ```bash
   sudo journalctl -u ws-ckpt -n 100 --no-pager
   ls -ld /path/to/workspace /path/to/expected-subvolume
   ```

2. Verify that every parent directory of `/path/to/workspace` is a real
   directory (not a symlink), and choose one of the two actions below:

   - **Repair the symlink and keep ws-ckpt management** — create a fresh
     sibling backup directory and move the abnormal entry into it (so any files
     in a replacement directory or regular file are preserved for inspection
     without overwriting an earlier backup; stop if either command fails),
     recreate the symlink pointing to the verified live subvolume, restart the
     daemon, and verify that targeted `ws-ckpt status -w <ws_id> --format json`
     succeeds and `<ws_id>` is absent from `workspaces_without_watcher`:

     ```bash
     backup=$(mktemp -d -- /path/to/workspace.abnormal.XXXXXXXX) && mv -- /path/to/workspace "$backup/entry" && \
       ln -s -- /path/to/expected-subvolume /path/to/workspace && \
       sudo systemctl restart ws-ckpt && \
       ws-ckpt status -w <ws_id> --format json
     ```

   - **Exit ws-ckpt management instead (deletes all snapshots)** — only if you
     want to materialize a standalone plain directory and delete all snapshots
     for this workspace: stop tasks using the workspace, create a fresh sibling
     backup directory and move the abnormal entry into it (stop if either
     command fails), and run `recover` by `<ws_id>`:

     ```bash
     backup=$(mktemp -d -- /path/to/workspace.abnormal.XXXXXXXX) && mv -- /path/to/workspace "$backup/entry" && \
       ws-ckpt recover -w <ws_id>
     ```

## Interrupted operations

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

**Before `recover`, stop tasks in the workspace and have processes leave that
directory.** `recover` does not check for processes with cwd inside the
workspace; recovery can invalidate their working directories. Check this
yourself (for example, with `lsof +D <workspace>` or `/proc/*/cwd`). `--force`
also skips the interactive warning about this risk.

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
| The original workspace path is missing; only `<workspace>.pre-init-bak` remains, with no historical subvolume | First run `ws-ckpt recover -w <workspace>` to restore the backup, then run `ws-ckpt init -w <workspace>`. |
| The original workspace path is an empty directory or a symlink, and `<workspace>.pre-init-bak` exists, with no historical subvolume | Run `ws-ckpt init -w <workspace>` again; it restores the backup before initializing. |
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

## Important Notes

> **WARNING**: The workspace path configured for ws-ckpt must NOT be:
> - The root path (`/`)
> - Inside the daemon's mount_path
> - An active mount point (see below)
> - The Agent startup directory or any parent directory (validated at plugin level)
>
> The daemon rejects `/`, paths inside its mount_path, and active mount points; the plugin checks the Agent startup directory and its parents.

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

## FAQ

**Q: What happens if my filesystem is not btrfs?**
A: ws-ckpt creates a btrfs loop image on the host filesystem and loop-mounts it, providing full COW snapshot functionality regardless of the underlying filesystem type.

**Q: Can I use ws-ckpt with multiple workspaces?**
A: Yes. Use `-w` flag with each command to specify the workspace, or configure multiple workspaces via plugins.

**Q: How much disk space do checkpoints use?**
A: btrfs COW snapshots share unchanged data blocks with the live workspace,
without copying all file contents at creation. Later writes allocate new blocks
while snapshots retain the old ones. Actual usage depends on the changes,
metadata, and retained history; there is no fixed percentage guarantee.
Monitor the backend filesystem's actual usage and configure retention as needed.

[Back to the quick start](index.md)
