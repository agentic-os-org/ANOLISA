# ws-ckpt CLI Reference

[中文版](../../zh/ws-ckpt/cli-reference.md)

For the first checkpoint, start with the [quick start](index.md). This page covers
command syntax, independent examples, pagination, and machine-readable output.
For recovery procedures, see [Recovery and troubleshooting](troubleshooting.md).

## CLI Commands

| Command | Description |
|---------|-------------|
| `ws-ckpt init -w <workspace>` | Initialize a workspace for checkpointing |
| `ws-ckpt fork -w <workspace> -s <snapshot> --destination <path>` | Create an independent workspace |
| `ws-ckpt workspace list` | List registered workspaces and provenance |
| `ws-ckpt tree -w <workspace> [-s <snapshot>] [--all]` | Show workspace or local snapshot ancestry |
| `ws-ckpt promote -w <fork> [--prune-root] [--dry-run]` | Select a preferred fork and optionally prune other candidates |
| `ws-ckpt workspace delete -w <fork> [--dry-run]` | Remove one fork and its checkpoints |
| `ws-ckpt checkpoint -w <workspace> [-s <snapshot-id>] [-m <message>] [--metadata <json>] [--json]` | Create a new checkpoint. Omit `-s` to generate the snapshot ID automatically. |
| `ws-ckpt checkpoint --guarded --json -w <path-or-id> [--check\|--result]` | Check a registration, create a snapshot for that generation, or query its receipt. |
| `ws-ckpt rollback -w <workspace> -s <snapshot> [--preview] [--json]` | Restore a workspace to a checkpoint, optionally using JSON output |
| `ws-ckpt rollback -w <workspace> -n <num-ancestors> [--json]` | Rollback N ancestors |
| `ws-ckpt list [-w <workspace>] [--orphans] [--reverse] [--format table\|json] [--limit N] [--cursor TOKEN]` | List checkpoints; auto-page by default |
| `ws-ckpt diff -w <workspace> -f <from> [-t <to>] [--format text\|json]` | Show file changes; omit `-t` to compare with the current workspace |
| `ws-ckpt delete [-w <workspace>] -s <complete-id> [--force]` | Delete a specific checkpoint |
| `ws-ckpt status [-w <workspace>] [--format table\|json]` | Show current workspace status |
| `ws-ckpt cleanup -w <workspace> [--keep 20] [--preview]` | Remove old checkpoints, or show which ones would be removed |
| `ws-ckpt config [-g \| -w <workspace>] [--enable-auto-cleanup] [--auto-cleanup-keep <N\|Nd>]` | View/edit configuration |
| `ws-ckpt plugin install --runtime openclaw\|hermes` | Install runtime plugin |
| `ws-ckpt plugin uninstall --runtime openclaw\|hermes` | Uninstall runtime plugin |
| `ws-ckpt recover (-w <workspace> \| --all) [--force]` | Restore a plain directory or an interrupted initialization backup |
| `ws-ckpt unregister -w <workspace> [--force]` | Remove a registration only when its live subvolume is missing; restore no data |
| `ws-ckpt reload` | Reload daemon configuration (requires root) |
| `ws-ckpt daemon [--mount-path ...] [--socket ...] [--log-level debug\|info\|warn\|error]` | Start the daemon process. The default log level is `info`. Other values are rejected before startup. |

An ordinary checkpoint skips an empty workspace and exits 0. Use
[`checkpoint --json`](#checkpoint-json-output) to check whether it created a snapshot.

The `-w` selector accepts an absolute path, a relative path, or a generated
workspace ID. Only the generated ID format (`ws-` plus six lowercase hex
digits, optionally with a collision suffix such as `-2`) is looked up as an
ID; any other bare name, including `ws-project`, resolves as a relative path
from the CLI process's working directory. `init` accepts directory paths only.

From the workspace root, `ws-ckpt diff -w . -f snap-001` compares the snapshot
with the current files. From an immediate child directory, use `-w ..` for the
same workspace. Both selectors use the CLI process's physical working directory.
For `checkpoint --guarded --json --check` and `rollback --guarded --json --check`,
`-w grel` and `-w ./grel` resolve against the CLI process's current directory.
The resulting path must match the registered path, including any final workspace
symlink. Standalone `-w .` and `-w ..` retain the CLI's physical-directory
resolution; they do not discover a registered workspace anchor. Paths that still
contain parent components after resolution, such as `-w ./..`, are rejected.
Absolute selectors pass through unchanged. For subsequent guarded rollback
preview or execution, use the check's returned `registered_path`. Creation and
`--result` for guarded checkpoints still require the returned workspace ID.

The daemon enforces Unix peer-UID authorization on the IPC socket: root (UID 0)
has full access, while non-root callers may only operate on workspaces they own
and cannot reload global daemon configuration (`ReloadConfig` /
`ReloadGlobalConfig`). Read-only static namespace metadata and global daemon configuration queries
(`list`, `--orphans`, paginated lists, `status`, `ws-ckpt config`, `Config`, and
`ConfigOverview`) remain readable by local non-root users, while change-activity
reads (`diff`, `rollback-preview`, and V2 guarded preview), all mutating
operations, and global `delete` resolution remain scoped to caller-owned
workspaces. For
unregistered paths (`init`, auto-init `checkpoint`, and unregistered `recover`),
non-root callers may not pass symlink paths and must own both the workspace
directory and its immediate parent directory (for workspaces placed directly
under a shared root-owned parent such as `/tmp` or `/srv`, create a user-owned
parent directory or initialize as root). Registered workspaces persist their
owner UID on initialization so owners retain `recover` and `unregister` access
even if the live subvolume target is missing after a restart or failure. Legacy
pre-upgrade indexes without a persisted `owner_uid` attempt to backfill and
persist the owner UID from the live workspace on startup; if that startup save
fails (leaving the backfilled UID in memory only) and the daemon exits
abnormally before a later save while the live subvolume is also missing, the
workspace fails closed and must be recovered or unregistered by root. Upgrade
the daemon, CLI, and `cosh` together for `ErrorCode::PermissionDenied`.

New checkpoint IDs must not contain control characters (such as newline or tab).
Existing snapshots with those IDs remain available for deletion, rollback and diff.
`list` table output escapes control characters and backslashes in snapshot IDs,
workspace paths and messages; JSON retains the original field values using JSON
escaping. The `status` table and command receipts also escape control characters
and backslashes in displayed workspace paths and IDs.

For scope, retention settings, and reload behavior, see
[CLI-Based Configuration](configuration.md#cli-based-configuration). Plugin setup
is covered in [Agent integration](framework-integration.md#plugin-installation).

### Examples

The commands below are independent, single-command examples, not a complete script
intended to be executed in order. Snapshot IDs such as `snap-001` and `snap-002`
are illustrative; replace them with actual snapshot IDs when using these commands.

`init` accepts directory paths only. Relative paths are resolved from the
caller's working directory, so a bare name such as `ws-abc123` is still a path,
not a registry ID. Re-initializing an already registered path returns
`AlreadyInitialized` without migrating or replacing it.

```bash
# Initialize a workspace
ws-ckpt init -w /home/user/projects/my-project

# Create a checkpoint
ws-ckpt checkpoint -w /home/user/projects/my-project -s snap-001 -m "before refactor"

# Create a checkpoint with an automatic ID and JSON output
ws-ckpt checkpoint -w /home/user/projects/my-project --json

# Specify the ID, message and metadata and get JSON output
ws-ckpt checkpoint -w /home/user/projects/my-project -s snap-002 -m "before edit" --metadata '{"source":"cli"}' --json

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

# Show which checkpoints a cleanup would remove
ws-ckpt cleanup -w /home/user/projects/my-project --keep 20 --preview

# Cleanup old checkpoints, keep last 20
ws-ckpt cleanup -w /home/user/projects/my-project --keep 20

# Enable auto-cleanup for workspace
ws-ckpt config -w /home/user/projects/my-project --enable-auto-cleanup --auto-cleanup-keep 7d
```

If the daemon returns an unexpected reply, the text rollback preview exits
nonzero and reports the error on stderr.

### Previewing a manual cleanup

`cleanup` keeps the newest `--keep` unpinned snapshots. It never removes pinned
snapshots, and skips entries whose storage is already missing. Snapshots with the
same creation time are ordered by ID.

Add `--preview` to see the result without deleting anything. The output shows:

- how many snapshots would be removed, with the IDs of up to 20 of the oldest
- how many unpinned snapshots would be kept, and the oldest of them
- how many pinned and missing entries are skipped

The preview reflects the snapshots at that moment. A later cleanup selects them
again, so new, deleted or newly pinned snapshots can change the result.

Preview needs an updated CLI and daemon. With an older daemon, the command exits
nonzero and deletes nothing. It does not cover scheduled cleanup.

### Creating an independent workspace from a snapshot

`fork` copies one snapshot into a new workspace that has its own writable
subvolume. The source workspace and the fork never see each other's writes, and
the fork starts with a pinned `fork-initial` checkpoint so it can be rolled back
to its starting point.

```bash
# Fork a snapshot into a new workspace; the parent directory must exist and
# the destination must not exist yet
ws-ckpt fork -w /home/user/projects/my-project -s snap-001 \
  --destination /home/user/projects/my-project-variant

# Machine-readable output, including the source workspace and snapshot
ws-ckpt fork -w /home/user/projects/my-project -s snap-001 \
  --destination /home/user/projects/my-project-variant --format json

# Show the fork provenance around a workspace
ws-ckpt tree -w /home/user/projects/my-project-variant

# Walk to the root and show every descendant
ws-ckpt tree -w /home/user/projects/my-project-variant --all --format json
```

`--destination` always names a path, even for names like `ws-abcdef`.
Relative paths start in the CLI's working directory. The CLI rejects paths
that cannot be represented in UTF-8, including a non-UTF-8 working directory
for a relative destination.

A fork inherits its source workspace's recorded owner UID. Non-root callers
must own the source and the destination's parent directory. They must own
the registered family to promote, prune or delete a fork. `workspace list`
and `tree` expose static metadata under the same rules as `status`.

Each fork records its source in `fork-origin.json` beside the new workspace's
snapshot index. `tree` reads those records and shows the target, its parent, its
siblings and its direct children; `--all` shows the whole tree under the root.
Unreadable records and ancestry cycles produce errors. Removing a workspace that other
forks name as their source re-points those forks at its own source, so the chain
stays connected and `tree --all` still reaches them; the dropped hop stays in the
record and `tree` keeps showing it. Forking the same snapshot
concurrently is supported: exactly one fork owns a destination, and a losing fork
fails without touching the winner's registration.

The destination appears only after the workspace is complete, so a reader that
resolves it never sees a half-prepared fork, and a fork that fails before
publishing deletes only data nobody could have written to. On success,
`--format json` prints one object including `elapsed_secs`.

If the destination is visible but the daemon cannot save its registration,
`fork` exits with an error and reports the workspace ID. Keep the link and
data intact. Fix the reported storage error and restart the daemon. It uses
`fork-pending.json` beside the index to restore the original ID when the
destination still links to the expected workspace. This check also runs if
the daemon stopped before sending a response. Verify with
`ws-ckpt status -w <destination>` before retrying. If the link is missing or
points elsewhere, the daemon leaves the pending fork untouched. Check the
daemon log and verify the original link target before restoring the link
and restarting.

### Keep a fork or remove candidates

Use `ws-ckpt workspace list --format json` to find workspace IDs. Check one
with `ws-ckpt status -w <id> --format json`. The provenance includes the source
snapshot, its availability, the former parent after reconnection and the time
the current preference was set. `tree -w <id> -s fork-initial --all` shows the
local checkpoints, including the head and initial checkpoint. Use `--format json`
for structured output. Forks isolate files only. Processes, memory and external
effects remain shared.

`source_available` is true only when the indexed source snapshot still has
the recorded Btrfs subvolume UUID. Reusing its name does not restore that
identity. Older records without a UUID report false. You can still roll back
to the fork's own `fork-initial` checkpoint while it exists.

The snapshot tree reports `initial: true` only when the local checkpoint's
Btrfs UUID matches the one recorded at fork creation. If you force-delete
`fork-initial` and reuse its name, the replacement reports false. The flag
is also false when the local UUID is missing or cannot be verified.

Run these examples separately. Set `FORK_ID` to a registered fork ID.
Stop processes using the affected workspaces and back up any results you need.

```bash
ws-ckpt promote -w "$FORK_ID"
ws-ckpt promote -w "$FORK_ID" --prune-root --dry-run --format json
ws-ckpt workspace delete -w "$FORK_ID" --dry-run --format json
```

A plain promotion replaces the preference for that tree. Repeating it preserves
the original selection time. Deleting a fork removes its live data and local
checkpoints, reconnecting its children to its parent. Pruning preserves only
the explicitly selected fork, even if another fork was preferred. It moves the
selected entry to the original path and removes the old root last. The two
entries must support atomic exchange on the same filesystem.

If you fork again from the survivor, you can keep it again with
`promote -w <id-or-original-path> --prune-root`. Preview and confirm the new
plan as usual. The survivor keeps its ID, entry and checkpoints. Only the
other candidates are removed. This requires a previously promoted fork at
the root. An ordinary original workspace remains ineligible.

After `recover` returns the original root to an ordinary directory, you can
still preview and delete a fork with no children at any depth. For example,
in `R → B → C`, deleting C leaves B and the restored directory R untouched.
Pruning requires the original root to remain registered.

**Deletion is irreversible.** Review the IDs and paths in the preview. To
proceed, omit `--dry-run` and type `DELETE` at the prompt. For automation,
pass `--confirm` with the exact `plan.digest` from the reviewed JSON preview.
A changed plan needs a fresh preview. If interrupted, fix any reported
storage error and restart the daemon to resume the recorded operation.
While removal is pending, guarded checkpoints and rollbacks on reserved
workspaces reject new writes. Existing receipts remain queryable with
`--result` while the workspace is registered.
Preserve the state directory, links and subvolumes. Wait for completion
before downgrading. Restarting cannot recover deleted data.

If a recorded prune or single-fork deletion cannot finish, the daemon reserves
the affected tree and paths. This includes the old path of an unregistered
fork and children already reconnected to its parent. Other trees remain
usable. For registered workspaces, look for
`recovery pending` in `workspace list` or `status`. With `--format json`, check
`workspaces[].recovery_pending` in the list or
`workspaces[].provenance.recovery_pending` in status. Missing provenance means
the status query could not confirm recovery. Check the daemon log for the path.
If a new file occupies the old fork path, move it somewhere safe, keep the
journal intact and restart the daemon. Verify that the flag clears before
resuming writes. An unreadable journal or an ambiguous recovery scope can
still prevent startup.

### Checkpoint JSON output

`ws-ckpt checkpoint --json` writes one JSON object to stdout. Without
`--guarded`, it reads no operation from stdin. When the CLI creates a
snapshot, it returns the actual snapshot ID.

```json
{
  "created": true,
  "elapsed_secs": 0.214,
  "schema": "ws-ckpt.checkpoint.v1",
  "snapshot_id": "snap-002",
  "status": "succeeded"
}
```

An empty workspace also gives exit code 0. Check `created` before using
the snapshot. A skipped checkpoint returns a reason and omits `snapshot_id`.

```json
{
  "created": false,
  "elapsed_secs": 0.203,
  "reason": "Empty workspace, no snapshot created.",
  "schema": "ws-ckpt.checkpoint.v1",
  "status": "skipped"
}
```

| `status` | `created` | Exit | Meaning |
|---|---|---|---|
| `succeeded` | `true` | 0 | `snapshot_id` is the actual ID, including after automatic ID retries. |
| `skipped` | `false` | 0 | No snapshot was created. See `reason`. |
| `known_no_effect` | `false` | 1 or 2 | No new snapshot was created. Argument parsing errors exit 2. Invalid metadata, duplicate explicit IDs and connection failures exit 1. |
| `unknown` | `null` | 1 | Creation could not be confirmed, for example after a lost reply. Check `list` before retrying. |

Failures include `code` and `message`. The result describes snapshot creation only.
The daemon may have initialized the workspace. Only guarded mode supports
`--check` and `--result`.

### Guarded checkpoints

For automated checkpoints, run `ws-ckpt checkpoint --guarded --json --check -w <registered_path>`
using the exact registered path. Supply the returned workspace ID to `-w` for creation
and for `--result`. Both read the [same JSON operation](../../../../src/ws-ckpt/docs/design/guarded-checkpoint-v2.md#guarded-checkpoint-cli-json-contract)
from stdin. A changed generation rejects the request. After a lost reply, query
the receipt with `--result` before taking further action.

With `--guarded`, a task can take a snapshot of an empty workspace and later
roll back to that state. Check `evidence.outcome.Created.snapshot_id` for the
snapshot ID. An older daemon may return `Skipped` in `evidence.outcome` even
when `status` is `succeeded`. In that case, it created no snapshot.

A workspace can retain 1000 guarded checkpoint receipts. If all slots are occupied
by live snapshots, creation stops with `EvidenceCapacityReached`. Review snapshots
before deleting any. For example, `ws-ckpt cleanup -w <workspace> --keep 100`
deletes older eligible snapshots across the workspace, including manual ones.
Add `--preview` to check the selection first.
Scheduled cleanup is off by default. Its default interval is 24 hours, so a busy
workspace can fill up between runs.

### Listing large snapshot histories

`list` uses byte-bounded cursor pages internally. With neither `--limit` nor
`--cursor`, the CLI follows every cursor and preserves the original output
contract: JSON is one array and table output is one complete listing. If a later
page fails, JSON emits no partial array and exits non-zero.

Use `--limit` or `--cursor` to request exactly one page:

```bash
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --format json
ws-ckpt list -w /home/user/projects/my-project --limit 1000 --cursor '<next_cursor>' --format json
ws-ckpt list -w /home/user/projects/my-project --reverse --limit 20 --format json
ws-ckpt status -w /home/user/projects/my-project --format json
```

`--orphans` uses the same pagination and restricts results to recovered orphan
snapshots. Keep this filter unchanged when continuing a cursor.

Explicit-page JSON is an object with `snapshots` and `next_cursor`. Pages sort
oldest first by `(created_at, workspace_id, snapshot_id)` by default. Use `--reverse`
for newest-first output and repeat it when continuing a reverse cursor.
This option requires an updated CLI and daemon. The opaque cursor keeps the
workspace scope, sort direction, and the last key observed in that direction
when the first page was built. Inserts beyond that bound stay out of the
traversal. Inserts within the remaining range and deletions can still affect later
pages. For a mutation-free,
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

[Back to the quick start](index.md)
