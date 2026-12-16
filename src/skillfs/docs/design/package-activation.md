# Activation of Skills in read-only packages

[中文版](package-activation_zh.md) · [Agent Plugins 1.0, P3](agent-plugins.md#4-skill-activation-and-provenance)

**Proposal for SkillFS and sec-core maintainers.** A user who approves
one Skill must get the same version through the package and its projection.
The package stays read-only. Approval covers the Skill and its companion
files. The client controls MCP servers and extensions separately.

At ANOLISA `ef1983d49`, [mount options](../../crates/skillfs-cli/src/mount_file.rs)
exclude package activation. The [sec-core ledger](../../../agent-sec-core/v2/crates/asc-capability-skill-sec/src/ledger.rs)
keeps versions under the live Skill. [Publication](../../../agent-sec-core/v2/crates/asc-capability-skill-sec/src/activation.rs)
updates both a file and an extended attribute there. The
[control writes](control-socket-resolver.md#relationship-to-activation-writes)
and [command fallback](../security/external-decision-protocol.md#fallback)
also use that directory. Keep package activation disabled until both
components support external state and pass the checks below. Existing
non-package mounts keep their protocols.

## One identity per Skill

The package store and both mounted views now share a directory identity.
The S1 server can query the store through `with_packages`. The CLI still
disables the control socket for package mounts. External state and
refresh require the sec-core integration described below.

For package root `/srv/reports` and Skill `summarize`, both
`/plugins/reports/skills/summarize` and `/skills/summarize` use
`canonicalSkillDir = /srv/reports/skills/summarize`. Preserve the
absolute, lexically normalized package root before resolving it for I/O.
Use its `skills` directory as `canonicalRoot` and `summarize` as
`skillId`. Keep [notify v2](notify-v2.md) unchanged. Two package roots
with the same Skill name have separate records.

At mount time, index the accepted Skills by canonical path. Extend the
[S1 resolver](control-socket-resolver.md) to check this index before
applying the legacy single-root rules. Resolve a contained
directory link with the [package loader](../../crates/skillfs-core/src/plugin/containment.rs).
Bind the entry to the verified physical directory and its device and inode.
Return the physical path and identity to sec-core for scanning. On each
access, apply the policy of the Skill that owns the resolved target.
Reject ambiguous ownership, changed identity and unknown resolver
requests inside a managed package. Reserve `managed=false` for paths
outside managed roots.

## Publication and refresh

The operator supplies one absolute state root per security domain. Keep
it separate from all sources and the mount. Only sec-core can write it.
SkillFS needs read access. Deny the workload direct access. Both components
verify ownership and permissions and open directories relative to trusted
descriptors without following links. Reject an unsafe root at startup.
Keep the trusted state and package trees free of shared file aliases.

Use a directory `S` below this root named by the lowercase SHA-256 hex
digest of the UTF-8 bytes of `canonicalSkillDir`. The digest selects a
directory. The signed manifest binds the snapshot to the full identity.

1. Under its [per-Skill lock](../../../agent-sec-core/v2/crates/asc-capability-skill-sec/src/service.rs),
   sec-core checks the source identity and verifies the signed manifest
   and snapshot contents. Publish the complete immutable snapshot at
   `S/.skill-meta/versions/<version>.snapshot` before selecting it.
2. For file activation, sec-core atomically replaces
   `S/.skill-meta/activation.json` by rename on the same filesystem.
   Keep [schema 1](../../crates/skillfs-fuse/src/security/activation.rs).
   A relative target selects that snapshot under `S`. A null target hides
   the Skill during a block or pending review. Ignore activation
   records and extended attributes in the package.
3. After publication, sec-core releases the Skill lock. It then requests
   a reload by `canonicalSkillDir`
   over the [authenticated control socket](control-socket-resolver.md#endpoint).
   This proposed operation carries no target path. Reject legacy
   `meta.writeActivation` and `meta.setActivationXattr` for package entries.
4. SkillFS serializes reloads per Skill. At startup and on each reload,
   it reads the latest record or queries the decision provider. The
   provider can acquire the same lock. This query must not trigger
   another reload. For a snapshot, validate the exact relative path and
   pin its directory under `S`. Replace the mapping for both views and
   invalidate cached entries before acknowledging the result. Keep
   old snapshots until readers release them.

If sec-core receives no acknowledgement, it reports a pending update
and retries the reload against the latest record. Reconcile at startup.
A decision takes effect when SkillFS installs the mapping for both views.
If a read or validation fails, SkillFS installs `Hidden` and reports the
reason. New opens cannot fall back to live files. Open transformed
handles retain their bytes.

For a package rollback, select an approved snapshot under `S` and
repeat the publication and reload steps. Keep the source files intact.

## Decision command

Keep file mode and command mode mutually exclusive. For a package,
require an explicit provider contract for external snapshots. The
proposed `fallback` uses `targetKind = relative_to_state_dir` and the
same relative snapshot path under `S`. Pass the canonical identity and
the verified live path to the provider. Require the returned identity to
match the request. SkillFS derives `S` from the indexed identity. Reject
absolute paths, traversal and targets outside the selected Skill.
Keep the v1 protocol for legacy providers. Only an explicit `current`
decision can select the verified live source. Hide the Skill on `hidden`,
an invalid response or a provider error.

## Review and acceptance

Before enabling P3, both teams must agree on the state root configuration
and account permissions, the reload request and acknowledgement, and
the provider version that carries the canonical identity and new target
kind. Keep unsupported combinations disabled.

Use a read-only package filesystem such as SquashFS and an authenticated
socket in an owner-only directory. Check both views after each operation.

| Test | Expected result |
| --- | --- |
| Query the decision provider during a reload. | The query can acquire the Skill lock. One request produces one acknowledgement and no further reload. |
| Approve, switch versions, roll back and revoke. Interrupt publication before rename and retry after a lost acknowledgement. | Both views select the same complete version or hide the Skill. Package files and extended attributes stay unchanged. |
| Start and reload with missing, unreadable, malformed or untrusted per-Skill state. Test a missing snapshot and an invalid command fallback. | New lookups and opens fail for that Skill. Other Skills remain available. |
| Use identical names in two packages, a contained directory link and an alias through another Skill or package resource. | Each path follows the target Skill's policy. A same-Skill link works. No listing, discovery entry or inbox path exposes hidden content. |
| Write to a hidden Skill, reserved `.skill-meta` and a visible read-only file. | Return `ENOENT`, audited `EACCES` and `EROFS`, respectively. |
