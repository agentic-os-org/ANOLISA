# ActPlane File-Enforcement Compatibility Profile

[中文版](actplane-file-enforcement-profile_zh.md)

## Status

Implemented and validated on Alibaba Cloud Linux with kernel
`6.6.102-6.alnx4.x86_64`. This is a temporary compatibility layer for the
official ActPlane revision `a62e5d9d96f91101cda019519053e950d532380a`; it
should be removed after equivalent behavior is accepted upstream.

## Decision

AgentSight keeps ActPlane as a revision-pinned Cargo dependency instead of
vendoring its source or adding a Git submodule. The enforcer build fetches that
exact upstream revision and applies the reviewed patch queue in
`patches/actplane/`. A patch that no longer applies or a source tree containing
any unreviewed change stops the build, making upstream drift explicit.

The systemd service selects `ACTPLANE_PINNED_PROFILE=file-enforcement`. This
profile reserves only the maps, tracepoints, and BPF-LSM program required for
the first gradual-enforcement scenario: blocking an Agent process from opening
a configured sensitive file. Startup fails if BPF LSM is inactive, the profile
name is unknown, or an existing bpffs singleton has a different hook set.
The singleton also carries a pinned metadata alias containing its ActPlane
revision, profile, and compatibility schema; missing or mismatched metadata is
treated as an explicit migration error.

## Why a Reduced Profile Is Required

The pinned upstream full profile cannot load on the validated kernel for two
independent verifier reasons:

1. The `trace_openat_exit` and `trace_rename_exit` programs require a 544-byte
   combined BPF stack, while the kernel verifier limit is 512 bytes.
2. `enforce_path_truncate` calls `bpf_d_path`, which is not permitted for that
   BPF-LSM hook on the validated kernel.

The reduced profile does not weaken the declared file-open policy. It avoids
loading unrelated data-flow tracepoints and file hooks that are outside the
current product scope. Network blocking, process execution blocking, taint
propagation, and temporal policy enforcement remain follow-up profiles and
must not be presented as enabled by this profile.

## Content-Loss Mediation Coverage

Delete protection alone does not preserve file content, so the file-guard
backend mediates the content-loss entries that the validated kernel permits:

- `truncate(2)` is mediated by `enforce_path_truncate` without `bpf_d_path`:
  the inode-only variant matches the registered canonical path of the target,
  and structured policies classify the parent/dentry pair from the hook
  arguments. `ftruncate(2)` and `O_TRUNC` opens are mediated by
  `enforce_file_truncate`, which the kernel also invokes for truncating opens.
- Exact-file ordinary-write protection installs an `INODE_GUARD_WRITE` inode
  guard at activation, checked by the mediation hooks before their deep
  chains at constant stack cost: the inode-only profile denies writable
  opens at `enforce_file_open`, the advanced profile denies new writable
  mappings at `enforce_mmap_file` (its `enforce_file_open` resolves paths
  instead of checking the guard), and both deny `write(2)` and truncates at
  the permission and truncate hooks.
- Denying writable opens of guarded inodes closes new-mapping entries that
  need a fresh open. A descriptor already held at apply time needs no new
  open, so the apply-time preflight also rejects writable file descriptors
  of protected paths (via `/proc/<pid>/fd` and `fdinfo` access modes) in
  addition to shared mappings. Profiles with the advanced tracepoint budget
  additionally attach `enforce_mmap_file` and `enforce_file_mprotect`.
- Mappings and descriptors that already exist when a binding is applied
  cannot be revoked by any LSM hook. Apply therefore scans `/proc/<pid>/maps`
  and `/proc/<pid>/fd` over the whole target process tree and rejects the
  binding with `preexisting_writable_map` or `preexisting_writable_fd` when
  write access to a content-protected path is present, instead of claiming
  coverage it cannot enforce. For structured policies the scan covers only
  targets that request ordinary-write protection, because structured delete
  protection leaves writes genuinely unmediated. Legacy guards are always
  covered: their `block unlink` clauses lower to write-op rules, so even a
  delete-only legacy binding mediates writes and implicitly promises content
  coverage.
- Path stability: the inode entry also guards every ancestor directory of a
  guarded file against rename and removal inside the bound domain, so path
  relation changes cannot detach a protected entry from its authored path.

Known boundaries: stores through a shared writable mapping created after
binding are not mediated for directory-tree targets in either profile,
because mapping stores never reach the write or truncate hooks and neither
profile denies writable opens of tree members; exact-file targets close this
entry at the writable-open denial in the inode-only profile and at the
mapping hook in the advanced profile, and pre-existing mappings and writable
descriptors are rejected at apply time. Unknown path
classifications remain fail-open for phase-one ordinary writes. The apply-time
scan renders paths and resolves exact identities in the enforcer's mount
namespace while topology resolution uses the target's view, so tree-scope
prefix matching can silently fail open for targets inside a different mount
namespace, and an exact path that resolves to different files in the two
namespaces can mismatch silently as well; tree paths whose authored form
contains symlink components mismatch for the same reason, because the
topology follows symlinks while the scan matches the canonical paths rendered
by `/proc` lexically (exact scope stays identity-based and unaffected); with
the advanced kernel object and a legacy DSL policy the scan has no protected
identities to match and is a no-op. The scan is a snapshot: access created
between the scan and domain activation (inherited or freshly opened
descriptors, new mappings) is not observable and is only covered once the
hooks are attached. Unlinked files still render in `/proc` with a
" (deleted)" suffix that satisfies tree prefix matching, so held write
access to a removed tree file rejects the apply; this fail-closed behavior is
kept because `linkat(AT_EMPTY_PATH)` can re-attach such an inode.

## Exact-file read protection

The structured contract adds optional `protections.read`, defaulting to false.
The HTTP-owned template selects it through the
dedicated `POST /api/enforcement/file-read-bindings` route, so an older server
answers 404 instead of ignoring an unknown field and applying an open-only
policy; directory-tree read targets follow the separate contract below, and
backends without it reject them. Protocol v5 and the policy schema version
remain unchanged: omitted false fields preserve old payloads, while old
backends reject the unknown true field.

Activation installs `INODE_GUARD_READ` on the held device/inode identity.
The file-open, permission, mmap and mprotect hooks check this guard before
deep policy evaluation, reporting event operation 9 as `read`. The
`agent-file-guard` pinned marker advances to v6 and reserves mapping hooks;
health advertises `file_read_protection` only when every required link exists.
The read guard applies to aliases and previously opened read-only descriptors
without affecting unbound processes or implying delete/write protection.

Preflight uses identities resolved in the target topology to reject all
existing file mappings, including private and PROT_NONE mappings. This scan
cannot revoke previously read memory or provide atomic isolation against
concurrent process-tree/file-access changes. External file replacement or
secret rotation requires re-apply; dynamic topology and io_uring/AIO remain
outside coverage. Validation used synthetic files on ALinux 6.6 with an
isolated enforcer, HTTP server, UDS and pin root.

## Directory-tree read protection

`directory_tree` targets accept `protections.read` when health advertises
`directory_tree_read_protection`. The read route takes an optional
`kind: "directory_tree"`; an older server ignores the field and then rejects the
directory as a non-regular file, and an older enforcer rejects the target at
normalization, so neither side narrows the request silently.

Inode guards cannot follow entries created after Apply, so tree reads reuse the
name-based ancestry classification of delete and ordinary-write protection.
Lowering sets a per-domain `read_mask` for tree read targets only; exact-file
reads keep `INODE_GUARD_READ`, and exact-only policies therefore add no
per-read classification. When the mask is set, the open, read-permission, mmap
and mprotect hooks classify regular files and deny only PROTECTED results.
UNKNOWN stays allowed as for ordinary writes, because entries on internal
mounts never reach a namespace root. Directory listings and metadata are not
mediated.

Name-based classification would let a bound process copy an inode out of scope
by name. A new `path_link` LSM hook denies links that drop read bits (event
operation 10, `link`), and the rename guard denies moves that drop read bits as
well as replacing or exchanging a stable root or ancestor, whose substitute
would receive later secrets unprotected. Existing outside hard links cannot be
seen from the hook, so Apply walks the held tree in the target mount namespace
without following symlinks and rejects regular files with more than one link,
skipping subtree exclusions and stopping after 100,000 entries. The walk also
records each in-scope file identity, so existing mappings are rejected by
identity as well as by tree prefix: mappings made through bind aliases are
caught, and the prefix still covers mapped files already unlinked from the
tree. Hard links created later by unbound
processes and replacement of the root by unbound processes remain outside
coverage.

The activation record grows from 56 to 64 bytes, so every pinned profile marker
advances (file v8, credential v9, full v9, agent-file-guard v10) and old pins are
reinstalled instead of being reinterpreted. Validation covered the inode-only
object on Anolis 5.10.134 (BPF LSM, backported `bpf_loop`) with private pins:
engine map-level tests and an enforcer test that applies a real tree policy
with a bind alias, a submount, an exclusion and a held descriptor. The full
object for `bpf_d_path` kernels and both aarch64 objects were rebuilt but not
loaded on a live kernel.

## ACS cgroup v1 component preview

Applies to branch `feature/sight/cgroup-file-guard`, using the new nested capabilities and no inner cgroup version, with the opt-in `cgroup-file-guard` feature. It supports v1_memory and v2_unified, not mixed in one instance. Legacy PID commands, HTTP routes and the ActPlane release build remain unchanged; this is not a released ACS integration.

### Implemented features

| Feature | Current behavior |
| --- | --- |
| Ordinary file I/O | Check cgroup.read/write and file_syscalls in cgroup.coverage_modes. Explicit coverage_mode=file_syscalls denies reads, writes, append and truncation, including previously opened FDs. Directory listing and unrelated attributes remain allowed |
| Deletion and directories | cgroup.delete plus detailed deletion capabilities; coverage_modes does not restrict deletion-only full policies. Exact-file and same-mount tree deletion; new files/subdirectories, exact-name and existing-subtree exclusions. Overlapping rules remain deny-first |
| Binding lifecycle | One active Binding per container; atomic new-version replacement, failed-update retention, old-detach isolation, queries, explicit detach and release |
| Container recreation | Atomically update trusted configuration, then register the new identity; no Sight restart. Configuration omission does not detach old instances |
| Worker restart | A live Sight holder retains objects, rules, generations and history while restarting its enforcer worker |
| Denial auditing | Real kernel events associate with Binding versions. A 16 KiB ring, 128-event history and 1–64-event pages expose history_lost/kernel_dropped/malformed_events. Loss sets audit_ready=false without removing rules |

### Capability boundaries

- Full read/write admission is not implemented: cgroup.coverage_modes includes only file_syscalls, and full read/write requests reject. Existing mappings may still access data; all asynchronous paths, unlisted ioctl/special-filesystem operations and preauthorized operations are not guaranteed.
- Whole-holder/sidecar exit continuity, automatic safe reclamation and lossless permanent auditing are not guaranteed. Existing pins alone do not establish full recovery; incompatible pins reject adoption without clearing.
- Cross-mount, symlink, special-file and preexisting tree hard-link layouts reject. Directory ancestry is bounded at 64 levels; deeper/unknown identities conservatively deny. Replaced exact objects or changed identities need reapply; there is no automatic tracking.
- Roots and historical generations consume bounded capacity: eight roots, 256 Binding records, 4096 rules/boundaries, 4096 held references and 512 KiB policy metadata. Exhaustion rejects, not eviction or unlimited updates.
- Scope covers registered roots and descendants only. Outside-root migration, external execution services and same-process Session isolation are not automatically covered.
- Control authorization uses private socket permissions and explicit trusted_uid; there is no separate client-process or per-tenant Binding authorization. Business containers must not access control resources.
- No zero-overhead or unverified production-performance promise. Host Linux 5.10 v1/v2 verification does not replace actual ACS deployment acceptance.

### Integration and verification

Business tasks and Sight must share a kernel with active BPF-LSM, readable BTF, effective BPF/PERFMON and verified sufficient memlock. A trusted source provides real container cgroup directories and business file views; an ID or same-named sidecar file alone is insufficient. Shared PID, privileged, SYS_ADMIN/SYS_PTRACE and long-lived FD retention by the client are not required.

AGENTSIGHT_CGROUP_CONFIG starts the Sight holder and worker through the existing UDS with outer protocol_version=5 and cgroup.operation only, not HTTP/serve. Accept READY only for matching identity, Binding, coverage_mode and generation with enforced/coverage_ready; reconcile unknown outcomes before retrying, never detach first.

See the [interface contract](cgroup-file-protection-interface_zh.md) for configuration, requests, fields and errors. Build and test from `src/agentsight/`:

```bash
cargo build -p agentsight-enforcer --bins --example cgroup_file_guard --features cgroup-file-guard --locked
cargo test -p agentsight-enforcer -p agentsight-enforcement-protocol --test cgroup_control --features cgroup-file-guard --locked
```

Rebuild the feature-specific binary before isolated native tests; do not overwrite it concurrently with a non-feature build. Native ordinary-I/O/deletion/directory fixtures operate on isolated synthetic targets, not existing services.

## PID process-tree isolation

Select `ACTPLANE_PINNED_PROFILE=pid-tree-file-guard` for independent structured
file policies on up to eight non-overlapping PID trees. Each tree has one active
binding. Detaching tree A leaves tree B protected, and the same live root of A
can bind a new policy using a fresh binding ID. A has no policy between detach
and reapply; this is not an atomic replacement.

The kernel keeps tree membership separate from the active policy. PID and
kernel start time identify a process, and fork admission inherits its tree
before the child runs. The runtime publishes the active domain only after
staging succeeds and withdraws it before cleanup. An inode used by the
exact-file read/write fast path has one owner; a second binding targeting the
same inode is rejected rather than overwriting its protection.

The opt-in profile requires BPF LSM and kernel BTF. It accepts only structured
file policies; use the existing profiles for the policy DSL and credential
rules. Existing default profile selection is unchanged. The PID-tree profile
uses a distinct pin layout; stop the owner before changing profiles and
reapply desired policies after startup. A profile change does not preserve
coverage during daemon restart.

## Build Contract

`make build-enforcer` invokes `scripts/build-enforcer.sh`. The script:

1. uses the exact ActPlane revision declared by the AgentSight Cargo workspace;
2. accepts `ACTPLANE_SOURCE_DIR` for an approved mirror or pre-fetched checkout;
3. otherwise performs a shallow fetch into the Cargo target directory;
4. verifies the checkout revision and applies the compatibility patch once;
5. attests the patched loader and official prebuilt BPF object blobs, rejects
   tracked, untracked, ignored, or dirty-submodule inputs, and forbids
   `ACTPLANE_REBUILD_BPF`;
6. builds only `agentsight-enforcer` with the real ActPlane backend.

The source directory is cached for repeatable builds and protected by a build
lock. An incomplete cache, revision mismatch, source-attestation failure, or
patch mismatch fails with an actionable error instead of silently falling back
to the mock backend.

## Verified Closure

### Pinned runtime restart boundary

AgentSight reuses ActPlane maps and links pinned under
`/sys/fs/bpf/actplane/v1`. Policy cleanup alone does not consume records that
were already committed to the pinned ring buffer, so obsolete domain events
could otherwise exhaust the new enforcer's polling budget and delay current
violations.

The enforcer therefore prepares an exclusively owned singleton in this order:

1. acquire the ActPlane runtime lock and protect the enforcer process;
2. clear stale policy and capability state;
3. drain the finite pinned event queue before creating the live binding registry;
4. start the live poller, then report the backend ready.

Clearing capability state before the drain prevents old bindings from producing
an unbounded stream. Failure to open or drain the ring buffer fails backend
initialization: the service must not accept policy requests when it cannot prove
that event delivery starts at a clean ownership boundary. Reinstalling the pin
tree and merely ignoring unknown domain IDs were rejected because the former is
destructive and the latter leaves stale records ahead of live violations.

The isolated end-to-end validation used AgentSight on `127.0.0.1:17400`, a
dedicated UDS, and a dedicated bpffs root, leaving the existing service on port
7396 untouched. It verified the following sequence:

1. apply a policy binding for a live Python process and its `/proc` start time;
2. receive an `enforced` acknowledgement from ActPlane;
3. attempt to read the protected file and receive `EPERM`;
4. query a normalized violation containing the binding, session, rule, target,
   block result, and ActPlane revision;
5. detach the binding and receive HTTP 204;
6. reject invalid policy DSL and stale process identity with client-actionable
   HTTP responses.

## Upstream Exit Criteria

Submit the compatibility behavior and its regression tests to ActPlane.
After an upstream release provides a selectable minimal hook profile and
idempotent missing-map deletion, update the pinned revision, run the complete
upgrade matrix, and delete the local patch and Cargo source override.
