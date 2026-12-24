# Guarded Checkpoint V2

[中文版](guarded-checkpoint-v2_zh.md)

Guarded Checkpoint V2 is an append-only protocol for governed callers. It does
not change the legacy `Checkpoint` behavior. Legacy requests still perform lazy
bootstrap and auto-initialization; the three V2 requests accept only an already
registered workspace identity and never canonicalize, initialize, adopt,
repair, or re-register a caller-supplied path.

## Protocol flow

1. `WorkspaceIdentityV2` performs an exact lookup using the original registered
   path string. It returns the `ws_id`, the daemon's registered path, and an
   opaque generation token. The query also verifies at that point that the
   registered path resolves to `backend.data_root()/ws_id`; it performs no
   backend write.
2. `GuardedCheckpointV2` accepts only canonical `ws-<6hex>[-N]` workspace IDs.
   Under the per-workspace lifecycle lock and workspace write lock, it reads the
   live generation again. A token mismatch or unregistered workspace is
   rejected before the snapshot backend runs.
3. `CheckpointEvidenceV2` queries durable evidence by exact workspace,
   generation, checkpoint ID, operation digest, and Unix peer UID. It does not
   compare the current live generation because historical checkpoint evidence
   must remain queryable after a rollback.

## Generation identity

The daemon reads `BTRFS_IOC_FS_INFO.fsid` and
`BTRFS_IOC_GET_SUBVOL_INFO.uuid` from the same live-subvolume file descriptor,
opened with `O_NOFOLLOW`, and hashes them with the V2 domain separator. The FSID
distinguishes Btrfs filesystems, while the subvolume UUID distinguishes writable
subvolumes created by rollback within one filesystem. An ioctl error, all-zero
identity, non-subvolume root, or non-Linux environment fails closed. There is no
device/inode fallback.

The token identifies the writable-subvolume generation; it does not identify
every ordinary content write inside that subvolume.

The registered path is replaceable by the workspace owner, so it is only the
daemon's saved user-facing representation. V2 performs a point-in-time symlink
mapping check before identity resolution and creation. The daemon holds the
same locks while checking the generation and creating the snapshot. Both
operations use the internal live subvolume at `data_root/ws_id`.

## Guarded creation and evidence

Before the backend runs, guarded creation validates syntax, registration,
generation, ID conflicts, peer credentials, quiescence, and metadata. After a
successful snapshot, the daemon clones the snapshot metadata and evidence into
the next `SnapshotIndex`, strictly persists file contents, rename, and parent
directory, and only then publishes the state in memory.

Guarded creation takes a snapshot even when the workspace is empty. A managed
task can then roll back to the empty directory after writing its first files.
Ordinary `checkpoint` skips an empty workspace. Older daemons may also return
`Skipped` for a guarded request. Callers that require a recovery point must
check for `Created` in `evidence.outcome`. A `Skipped` receipt records that
the operation created no snapshot.

Evidence records the `caller_uid` obtained from the listener's `SO_PEERCRED`.
This is receipt attribution, not a daemon UID allowlist; the socket retains its
existing `0o666` authority model.

A checkpoint ID cannot be reused while its evidence is retained. An exact
guarded duplicate returns the original evidence without invoking the backend.
Legacy `Checkpoint` also refuses to reuse a retained ID, preventing old
evidence from claiming a new subvolume created under the same ID after cleanup.
A governed client with an incomplete write or response must reconcile through
`CheckpointEvidenceV2`, not replay the create request as a result probe.

## Retention and durability

Each workspace retains up to 1000 guarded checkpoint receipts. At capacity, the
daemon may evict `Skipped` records or `Created` records whose index metadata is
explicitly `missing`. A later query for an evicted record returns Unknown and
its ID may be reused. A successful cleanup or deletion removes evidence only
after the backend confirms deletion of the corresponding snapshot. Records
temporarily detached from the index but not confirmed deleted by the backend
cannot be evicted.

If all 1000 records describe `Created` snapshots that may still exist, a new
request is rejected with `EvidenceCapacityReached` before the backend runs.
This bound prevents the world-writable socket from growing the root-owned index
without limit; visible snapshots remain governed by the existing cleanup and
pin policies.

Each workspace has a separate limit of 256 guarded rollback receipts.
A receipt lets a retried operation ID return its recorded outcome.
When a new guarded rollback is admitted at capacity, after its generation
check passes, the daemon evicts `Succeeded` receipts whose
`resulting_generation` is no longer the live workspace generation, smallest
operation ID first. `Started` and `Unknown` receipts and the receipt that
produced the live generation are never evicted; if only those remain, the
request is rejected with `EvidenceCapacityReached` before the backend runs.
If an admitted rollback is then rejected before the backend rolls anything
back (for example `DiffMismatch`, `GenerationMismatch` on revalidation, or
`InsufficientSpace`), the evicted receipts are written back in the same
durable save that drops the reservation, so a failed attempt consumes no
receipt.

After eviction, a `--result` query for that operation returns
`evidence: null`. This only means that no receipt is held: it cannot be told
apart from an operation that was never recorded, and it does not show that
the rollback did not run. Replaying the original request is rejected with
`GenerationMismatch`, because it carries the generation from before that
rollback, so it can never roll back twice; this rejection does not reveal the
original outcome either. Eviction deletes the receipt from the index, and
running an older daemon does not restore it.

`GuardedCheckpointV2Rejected` means the backend did not run and the checkpoint
had no side effect. If the daemon returns the legacy `Response::Error` after
the backend starts, the caller must query the original operation's receipt
before drawing any conclusion about the outcome.

- A matching `Skipped` receipt confirms that the operation created no snapshot.
- A matching `Created` receipt confirms creation only if the corresponding
  snapshot metadata exists and `missing == false`.
- If the query cannot confirm either outcome, treat the result as `Unknown`.
  This includes a response with `evidence: null`.

C0 has no prepared journal or permanent receipt ledger, so a process crash
between backend success and evidence persistence may leave a permanent Unknown.
A strict parent-directory fsync can also report failure after rename succeeds,
so evidence may differ before and after restart. Guarded saves strictly fsync
the parent directory. Every legacy index writer performs at least temp-file
fsync, rename, and best-effort parent fsync, so later legacy checkpoint,
rollback, cleanup, delete, or orderly shutdown does not rewrite acknowledged
evidence into an unsynchronized file.

## Guarded rollback path representation

Guarded rollback preview and the diff recomputed immediately before rollback
require lossless UTF-8 paths. Btrfs dump paths are unescaped before UTF-8
validation. Invalid path bytes return `UnsupportedWorkspacePath`, with the dump
operation, path field (for example, `rename destination`), and original escaped
token in the daemon diagnostic. Raw non-UTF-8 bytes in ignored metadata fields
from btrfs-progs 6.1 do not fail path parsing.

This rejection occurs before backend rollback. If an operation was already
reserved, the daemon clears that reservation durably before returning the
rejection; failure to clear it retains the existing uncertain-outcome behavior.
Cosh maps the rejection to `CheckpointRestoreFailed`, `recoverable = false`,
and `details.guarded_rollback_rejection = "unsupported_workspace_path"`. It keeps
daemon diagnostic text private; use the ws-ckpt diff diagnostic to locate the
affected path. An unchanged path cannot be fixed by retrying. Ordinary rollback
without preview does not depend on this diff, but it does not provide the guarded
diff-digest check.

`UnsupportedWorkspacePath` is appended at bincode discriminant 16 in both
ws-ckpt and cosh; existing rejection discriminants 0–15 remain unchanged. Deploy
both components together to expose this classification. Older cosh clients
cannot decode the new rejection and fail closed with a non-recoverable protocol
error instead.

Legacy `Diff` and `RollbackPreview` requests preserve the same typed path
failure through the dispatcher as `ErrorCode::UnsupportedWorkspacePath`, appended
at discriminant 13 in both ws-ckpt and cosh's mirrored `WsCkptErrorCode`. Other
unclassified handler errors still use `InternalError`. The CLI prints the
dedicated code with the operation, field, and escaped path token. Legacy cosh
calls map it to `CheckpointRestoreFailed` with `recoverable = false`.

OpenClaw and Hermes recognize `cannot be represented as UTF-8` before generic
error substrings, preserving the diagnostic and stating that the failure is not
retryable until the filename is fixed. This also recognizes diagnostics from an
older daemon that labels the error `InternalError`. Hermes diff/rollback tool
handlers apply the mapping before returning errors to the model. Deploy the
daemon, CLI, and cosh together for the appended wire code; older CLI binaries
cannot decode it. Update both plugins to receive the explicit retry guidance.

## Backend space admission

Btrfs backends refuse a new subvolume when backend data or metadata usage is
at/above the 95% deletion guard, or when usage cannot be read. This covers the
checkpoint snapshot, the rollback snapshot, and the diff temp snapshot used by
rollback preview and revalidation. The refusal happens before any snapshot is
created or the workspace is moved, so guarded checkpoint and rollback return
`InsufficientSpace` instead of an uncertain outcome; a reserved rollback is
cleared durably first. Retry the same request after cleanup reclaims space.
Legacy requests return the existing `ErrorCode::DiskSpaceInsufficient` for the
same refusal instead of `InternalError`.

Cosh maps `InsufficientSpace` to `CheckpointCreateFailed` or
`CheckpointRestoreFailed` with `recoverable = true` and
`details.guarded_rejection` / `details.guarded_rollback_rejection =
"insufficient_space"`, using its own fixed message. The daemon diagnostic stays
private and is also logged by the daemon.

`InsufficientSpace` is appended at bincode discriminant 12 for checkpoint
rejections and 17 for rollback rejections in both ws-ckpt and cosh. Older cosh
clients cannot decode it and fail closed with a non-recoverable protocol error.

## Guarded checkpoint CLI JSON contract

`checkpoint --guarded --json` emits `schema` = `ws-ckpt.checkpoint.v1`.
With `--check -w <registered_path>`, a successful response includes
`status` = `compatible`, `registered_path`, `ws_id` and `generation`.
For each new submission, check the generation before validating the saved
registration against the current registration link.

For creation and `--result`, pass `-w <ws_id>` and the same operation on stdin
(up to 4096 bytes). The JSON object contains the returned `ws_id` and
`generation`, a unique `checkpoint_id`, and a caller-defined `operation_digest`.
Both generation and digest are arrays of 32 bytes. Optional fields are a
`message` string and a `metadata` JSON value. Bind the digest to the operation
including its content and preserve it for lookup.

Creation returns `succeeded` with matching `evidence`. A rejection before any
effect returns `known_no_effect`. For `unknown` or a lost reply use `--result`,
which returns `result` with the matching evidence or `null` if unconfirmed.
A failed check or lookup returns `error`. Failures exit nonzero.

## Guarded rollback CLI JSON contract

AgentSight accepts the exact schema identifier `ws-ckpt.rollback.v1`. The
`rollback --guarded --json --check` response confirms the registered workspace
and advertises `diff_json: true` when the CLI supports `diff --format json`.
The check works before any snapshots exist. A missing or false field leaves
the workspace snapshot controls unavailable.

Identity-phase failures carry the daemon's structured rejection: the failure
JSON reproduces the `GuardedCheckpointV2Rejected` code and message verbatim
(for example `WorkspaceNotFound` for an unregistered or non-exact path), and
execute mode reports `known_no_effect` because identity discovery is read-only
and precedes the rollback request. Genuine protocol anomalies and IPC failures
keep the generic `PreflightFailed` code.

Guarded execution and result lookup accept at most 4096 bytes of confirmation
JSON on stdin. AgentSight checks the same limit before launching the CLI.
Exceeding the limit is a pre-execution rejection.

## Compatibility and validation

New request and response variants are appended to the bincode enums. All legacy
discriminants and the legacy `SnapshotMeta` wire layout remain unchanged.
`SnapshotIndex.governed_evidence` uses `#[serde(default)]`, so an old JSON index
loads with an empty map. Failure to decode an identity request on an old daemon
means V2 is unsupported; a caller must not fall back to legacy `Checkpoint`,
which can auto-initialize.

This increment supplies only the ws-ckpt daemon protocol and persistence
foundation. It does not integrate the cosh-ng Gateway or Runtime and does not
admit checkpoint provider authority. Unit tests cover the Btrfs ioctl ABI,
fixed hash vectors, and non-Btrfs fail-closed behavior.

Pre-review revision `d9b704d7` was also exercised on a privileged x86_64 Linux
ECS using a private mount namespace and a temporary 1 GiB
device-mapper-backed Btrfs filesystem. The run covered real ioctl identity,
stale-generation rejection before backend execution, guarded creation,
duplicate idempotency, exact evidence, a real writable-subvolume rollback that
changed the generation, rejection of the old generation, evidence
reconciliation after daemon restart, and caller-UID mismatch rejection. All
temporary devices, filesystems, sockets, and runtime state were removed.

Power-loss injection, kill-during-rollback crash recovery, a release build, and
manual Terminal testing remain untested. Offline filesystem copies with the
same FSID and subvolume UUID are outside this protocol's identity threat model.
