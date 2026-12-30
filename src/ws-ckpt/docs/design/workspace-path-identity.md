# Workspace path identity and recovery confirmation

[中文版](workspace-path-identity_zh.md)

## Registration invariant

A workspace has one ID and one user-facing registration anchor. For live
registration, lookup, and conflict detection, `normalize_registration_path`
normalizes the parent of that anchor, following filesystem symlink and `..`
semantics without following the final workspace link. Missing ordinary parent
components can be retained for detached registrations; dangling parent symlinks
and unresolved `..` are rejected.

Persisted-state rebuild instead resolves saved anchors through
`resolve_persisted_registration_path`, which does not follow redirected parent
symlinks on restart. A canonical anchor whose parent chain consists of real
non-symlink directories is accepted directly. Legacy persisted paths (such as
`..` or parent-alias entries) migrate to a verified canonical anchor only when
backed by a live subvolume identity proof (`data_root/<ws_id>`) or, while the
live subvolume exists, a matching canonical anchor in `index.json` whose parent
chain contains no symlinks (preferring an unredirected `open_nofollow_dir`
walk). Any unprovable entry is kept as persisted—never rewritten through a
redirected parent symlink—after verifying it stays outside backend storage. In
all paths, the root directory and backend-internal paths are never registration
anchors.

Both registry directions are published under one short lock. Duplicate IDs or
normalized anchors fail before either map changes. No registry lock spans an
async operation or workspace lock. Persisted conflicting or internal anchors
fail visibly instead of silently selecting one owner.

An ID or registered anchor takes precedence over the current link target.
Checkpoint, rollback and workspace policy requests require a live registration;
recovery permits detached registrations. Global status remains read-only and can
list detached workspaces; targeted status retains its existing detached error.
Guarded V2 identity retains its stricter exact-registration-path contract.

Re-adoption accepts only a canonical direct child of the backend data root. An
existing index supplies its user anchor, which must still resolve to that live
root. With no index, a user-facing link and the matching snapshot bucket are
required. An internal path without a proven user anchor is refused.

## Recovery protocol

`RecoverPreview { workspace }` resolves the request in the daemon and returns
`RecoverPreviewOk { preview }`. `RecoveryPreview` contains `ws_id` (absent for
orphan backup recovery), `registration_path`, `snapshot_count`, and an opaque
`confirmation_digest`. Snapshot count covers actual directories selected by the
backend for deletion, including unindexed snapshots.

The CLI displays this result and sends `RecoverConfirmed { preview }`. The daemon
addresses the returned ID rather than resolving the original alias again, then
recomputes the preview under the initialization and workspace mutation locks.
A changed target, indexed snapshot set or physical deletion set requires a new
confirmation. Orphan previews bind to the backup and report zero deletions:
that recovery retains migrated storage and snapshots. `--force` still uses the
same preview and revalidation, skipping only the interactive prompt.

The new bincode enum variants are appended; existing request and response tags
are unchanged. Legacy `Recover` remains available to old clients. New CLI builds
require a daemon supporting preview and fail visibly rather than falling back to
an unchecked recovery. Upgrade or roll back the CLI and daemon together.

## Recovered snapshot provenance and deletion

Filesystem reconstruction pins snapshots whose metadata is lost and records
those IDs in the index's `recovered_orphans` set. Existing indexes default to an
empty set. Provenance survives checkpoint writes and restarts and is removed
with the corresponding snapshot record. Pinning excludes recovered snapshots
from both Count and Age cleanup without inferring their original policy.

`ListOrphans { workspace }` is appended at request tag 28 and returns the existing
`ListOk` response, filtered by provenance rather than pin state. `SnapshotMeta`,
legacy request tags and response layouts remain unchanged. The CLI exposes this
as `list --orphans`; an older daemon does not support this request. Older index
writers may discard provenance, though they preserve the existing pinned flag.

Delete resolves only exact IDs, including global lookup and forced requests.
Global duplicate IDs require workspace scope. An absent ID is never reinterpreted
as a prefix of another snapshot; rollback and diff retain their prefix rules.
