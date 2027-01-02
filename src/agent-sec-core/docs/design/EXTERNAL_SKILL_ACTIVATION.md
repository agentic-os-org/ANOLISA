# External Skill activation

[中文版](EXTERNAL_SKILL_ACTIVATION_zh.md)

This local #13000 implementation follows the sec-core portion of the
[package activation proposal](../../../skillfs/docs/design/package-activation.md).
It connects exact read-only package sources to the actual Rust CLI → daemon UDS
RPC → SkillSec executor → signed ledger path. It does not enable SkillFS package
mount activation; external consumer/reload/provider negotiation remains #13001.

## Trusted deployment

The root-owned SkillSec configuration may opt in with
`externalActivation: {stateRoot, skillDirs}`. The operator creates one absolute,
service-owned state root without group/other write access, outside all source
and mount trees. `skillDirs` lists 1–1024 exact, disjoint physical directories.
They enter effective managed discovery scope, and the daemon pins device/inode at
startup. Missing sources stay unavailable until restart without disabling other Skills;
an unsafe state root still rejects startup. Physical directory aliases are rejected. Bindings overlapping configured SkillFS canonical/live roots are refused
so a direct source cannot silently become FUSE I/O. Existing root-owner config
checks, request authorization, direct-source ownership isolation and lock-time
revalidation remain in effect. RPC bodies cannot supply external paths or bindings.
Deployment must deny workload access and grant only SkillFS reader access.

The capability's `with_external_activation` prepares these direct-source bindings;
`with_external_state` also accepts trusted inode-pinned resolver mappings for a
future authenticated integration. `bind_external` attaches the configured mapping
during executor preparation. Unregistered sources retain source-local state and
xattr publication. A changed configured directory fails rather than being rebound.

## Storage and lifecycle

The lowercase SHA-256 of canonicalSkillDir's UTF-8 bytes selects the per-Skill
state directory. Signed manifests bind the full identity; snapshots are independent
copies. Source activation metadata and xattrs are ignored and preserved. Unsafe
state, shared file aliases and invalid snapshots are rejected. Existing snapshot
staging, hash/signature verification, fsync and atomic rename primitives publish
complete snapshots before schema-1 activation.json. Pending review selects null.

The existing scan/certify/decide/show/activate/export/audit/check workflows use the
external ledger. External rollback requires an explicit approved version and
publishes a new signed copy, without restoring source files. An external block survives later scans until an explicit allow/clear. Show adds
`externalActivation: {stateDirectory, refreshPending, decision}` for authorized inspection.
Startup discovery reconstructs configured bindings and uses the existing worker's
scan/activate path; no separate scheduler or private registry is introduced.

## Refresh and provider boundary

After a published activation, the executor calls `refresh_external` through the
`SkillEnvironment::reload_external` integration port, outside the Skill lock. A
provider query can acquire that lock and does not publish or recursively reload.
A durable random generation protects retry acknowledgements, including ABA updates.
Only a positive acknowledgement of an unchanged publication clears pending.
Overlapping attempts report the persisted marker after reacquiring the lock; a
late unconfirmed reply cannot report pending after another attempt confirmed the
same generation. Writes are serialized within the owning daemon; deployments
must use one daemon writer for a state root, not concurrent independent services.

The current SkillFS control contract has no external reload operation. The default
port returns Unsupported, retaining `refreshPending`/`activationPending` and an
explicit `refreshError`; activate and startup publication can retry. No guessed
control method or unverified acknowledgement is sent. The in-process consumer
fixture verifies acknowledgement loss/retry/reentrant queries at this port. It is
not evidence of authenticated SkillFS transport or an installed FUSE mapping.

The actual CLI `skillsec resolve <dir> --json` reuses Show RPC, prints one schema-1
provider object, and never writes. Ordinary trusted snapshots select
`relative_to_skill_dir`; external sources return hidden with null target/targetKind.
The existing v1 consumer cannot accept `relative_to_state_dir`, so that capability
selection is exposed only for sec-core inspection, not as a negotiated provider
wire version. `scan <dir> --json` supports the existing optional pre-step.

## Acceptance and unresolved integration

`tests/v2/external_activation_entry.py` starts actual root daemon and CLI binaries
with isolated config/state and real read-only Linux bind mounts. It can run the
same request through unmodified baseline binaries and modified binaries. It checks
approval, version switching, rollback, revocation, same-name isolation, pending
retry, v1 provider hiding, ordinary-source compatibility and unchanged package
hashes/mode/mtime/ctime/xattrs. A deliberate synthetic release update between
sessions establishes two historical versions; activation operations preserve the
subsequent fixed package. The test does not call the capability service directly.
It also injects an interrupted on-disk state between daemon sessions: a signed
revocation with stale latest/activation records remains hidden before the real
scan entry repairs publication. This models a disk split, not an actual power
loss or storage fault. Unit tests exercise restart reconciliation and temporary
cleanup, parallel decisions and overlapping acknowledgements.

Targeted tests additionally cover unsafe state, identity/snapshot tampering,
hardlinks, source replacement, owner isolation, lock release, lost acknowledgement
and concurrent/ABA publication. Before enabling SkillFS, maintainers still need to
agree on its state-root config and reader account, exact authenticated reload
request/acknowledgement and external provider version/identity parameters.
Canonical S1/package mapping, both FUSE views, cache invalidation, links/resources
and old handles remain joint acceptance with #13001. No released support or
complete end-to-end enforcement is claimed by these local tests.

## Isolated local protocol proposal

This development build can exercise sec-core's actual sender and provider before
an external SkillFS contract is agreed. This is an opt-in local proposal, not a
SkillFS-compatible protocol or a supported package mount configuration.

The root-owned daemon config accepts `externalRefreshProposalSocket` with an
absolute path to a separate, private service-owned Unix socket (mode 0600 in a
mode-0700 directory). The daemon verifies the kernel peer UID against its own
UID, caps the call at one second and the response at 16 KiB, and sends one JSON
line with `protocol = sec-core.external-activation.proposal.v1`, a fresh opaque
32-byte `requestId` array and `canonicalSkillDir`. No target path is sent. Only a
reply echoing all three values with both `packageViewInstalled = true` and
`projectionViewInstalled = true` counts as confirmation. The existing generation
check still rejects acknowledgements of a superseded publication. A missing
endpoint, invalid reply or incomplete confirmation leaves durable pending;
`skillsec activate` and startup publication retry through this same production
path. No periodic retry scheduler is added.

`skillsec resolve <canonical-dir> --json --external-protocol-proposal` reuses the
actual Show RPC and emits that proposal namespace, full canonical identity,
`decision`, `target`, `targetKind` and `refreshPending`. Only verified external
snapshots with exact `.skill-meta/versions/vNNNNNN.snapshot` targets can return
`fallback`/`relative_to_state_dir`; invalid selections return hidden/null. It
never returns `current`. Omitting the flag keeps the v1 output, which hides
external snapshots. The per-Skill state directory is still derived from the
canonical identity under an operator-provisioned state root; this proposal does
not negotiate that root or supply a new resolver mapping.

`tests/v2/external_activation_proposal.py` uses real CLI/daemon executables and
read-only mounts with a local Unix peer test double. It checks post-publication
sending, failed and mismatched replies, retry, confirmation, revocation/restart,
legacy hiding and source/xattr preservation. The peer only asserts installation;
it neither runs SkillFS nor proves both views were updated. Reader permissions,
the agreed authenticated transport/wire version, verified-live-path arguments,
and real dual-view enforcement remain joint validation requirements. Leave this
proposal configuration and CLI flag absent in ordinary deployments.

External refresh callbacks also run after releasing the executor admission permit, so a reentrant provider RPC can acquire admission alongside another worker. Per-Skill locking and generation checks still protect publication; ordinary-source admission is unchanged.
