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

The `feature/sight/cgroup-file-guard` worktree, based on ANOLISA commit
`1b09964d0f40510f4f1854f612ca8200b03e1906`, adds an opt-in **source-validation
component**, not a released ACS integration. `agentsight-enforcer` exposes
`cgroup_file_guard` only with the `cgroup-file-guard` feature. The default daemon,
Host PID backend, HTTP routes and attested release build are unchanged. The cgroup
subprotocol is now version 2 over v5 UDS/NDJSON, with minimal registration, optional
level validation and single-binding version replacement. An explicit
AGENTSIGHT_CGROUP_CONFIG wires verified container views through the existing UDS;
exact-file deletion now has a native apply path; read/write requests still fail
closed without complete mapping admission. Registration/query/release alone is
not READY. This is not full ACS acceptance.

### Implemented and verified

- A trusted caller supplies a memory cgroup directory FD and regular-file FDs.
  `RegisteredCgroup::verify` checks boot ID, v1 filesystem, controller presence,
  inode ID and complete-view root level. It does **not** authenticate the provider
  or prove the FD belongs to the claimed Pod/container; these remain integration
  responsibilities. A root FD alone does not grant private-directory traversal.
- The BPF component reads the current task's v1 memory controller using the BTF
  enum and matches `cgroup.ancestor_ids[root_level]`. It does not use local PID,
  v2 helpers, `bpf_d_path` or `bpf_loop`. The original 32-step parent walk allowed
  access from a 40-level subtree; direct ancestor identity fixed that fixture.
- Ten hooks cover tested exact-inode opens, ordinary reads/writes, unlink,
  truncate, rename, link, new mappings and mprotect. Root/descendant overlap is
  rejected; up to eight roots are reserved until unload. Full generations are
  staged before replacing one hash activation record. Stale/empty updates and
  root-capacity exhaustion retain the old active policy. Detach removes only the
  chosen root's activation. Old file references and rules are retained until
  unload, with a 4096-rule limit including previous generations.
- The source fixture was run on Anolis `5.10.134-19.2.an8.x86_64` with active
  BPF-LSM and separate PID/mount namespaces. Its 102 checks include denial,
  non-target allows, fork/thread, held FD operations, 40-level descendants,
  shared-inode isolation, failed updates, detach, mapping-preflight rejection and
  **expected gap reproductions**. The count is not 102 security guarantees. Workers retained their full available
  capabilities; this is not proof against administrative-capability attacks.

### ACS non-LSM integration checks

Two isolated runs used actual ACS Lifsea `5.10.134-18.0.13.lifsea8.x86_64`,
without loading BPF-LSM, changing boot parameters or granting the business
container additional capabilities. A raw-tracepoint fixture in the Sight
sidecar observed the business, Sight and SecCore memory cgroup identities.

- The sidecar requested only BPF, PERFMON and SYS_RESOURCE, with NoNewPrivs=1;
  neither privileged, SYS_ADMIN nor SYS_PTRACE was used. With unchanged effective
  capabilities, a minimal map and two-instruction program returned EPERM at
  64 KiB memlock and loaded successfully after raising it to 64 MiB. This is a
  test value, not a final minimum or capacity guarantee for the full component.
- After raising the limit, removing effective/permitted SYS_RESOURCE left only
  BPF/PERFMON; the minimal map, simple program and raw-tracepoint observer still
  loaded and attached. SYS_RESOURCE was used to raise the hard limit and can be
  avoided when the platform presets sufficient memlock before startup.
- With distinct PID namespaces, kernel memory cgroup IDs, root levels and names
  matched container-local directory inodes and Kubernetes container IDs. Newly
  launched child processes had the same container identities. All nine assertions
  in the later run passed.
- Both shared-volume views had equal device/inode identities, and the Sight
  read-only mount prevented writes. Private STREAM and SEQPACKET sockets carried
  CLOEXEC cgroup FDs. Cross-PID-namespace peer PID was zero; PID or shared UID0
  alone cannot authenticate SecCore.

These checks establish non-LSM loading and operation-time identity observation,
not released container discovery, registration or file-enforcement acceptance.
The fixture samples test getpgid calls, not an event-free complete discovery
inventory; no descendant cgroup was created through the read-only cgroupfs.
Trusted ownership/object integration remains incomplete, and reading an ID does
not satisfy the current RegisteredCgroup complete-view verification. Both test
pods were deleted and non-pinned observers unloaded; existing services and pins
were untouched.

### Directory execution and control-core source increment

- `RegisteredFileView` uses openat2 relative to a trusted directory FD, rejecting
  symlinks, cross-mount paths and noncanonical paths rather than resolving against
  the service root. Same-mount directory rules use runtime dentry ancestor
  boundaries to cover files and directories created after apply; existing subtree
  exclusions have per-target bitmaps without canceling overlapping target rules.
- The directory fixture passed 47 live checks: existing/new files, new directories,
  fork/threads, exclusions, non-target allows, link import/export denial, directory
  rename/removal, failed-update retention and detach.
  Arbitrary mount topology, exact-name exclusions, missing exclusion directories,
  existing hard-link aliases and preexisting mappings remain outside full support.
  Indeterminate file paths beyond 64 levels are denied rather than silently allowed.
- `RegisteredCgroup::verify_with_kernel` reads the current process's actual FD
  kernfs/cgroup identity, full level and ancestor array, retaining boot, v1 memory
  type and inode validation. A scoped bind-mount fixture rejects the old userspace
  parent walk and passes the kernel check, without shared PID, complete parent
  cgroupfs or additional SYS_ADMIN. This new source entry is not yet tested on ACS.
- `CgroupRuntime` and `CgroupControlService` provide a typed execution core, explicit
  UID authorization, registration conflicts, binding idempotency, generations and
  terminal-state checks; control disconnect does not detach. These are source APIs,
  not a replacement default daemon entry. The built-in object provider rejects
  commits lacking complete preflight and independent-lifetime proof; this is not
  yet an available product execution backend.
- `pin_kernel` retains maps/links only in a deployment-prepared private empty bpffs
  directory, without clearing other pins. Independent real-object holding and
  recovery takeover remain incomplete. The object channel is now exported and
  passes four real SEQPACKET/SCM_RIGHTS, type/count and UID-authorization regressions.
- Rule/tree maps allocate entries on demand. Control metadata is budgeted at
  512 KiB with at most 256 binding records, eight roots and 4096 rules/boundaries
  including retained generations. There is no fixed 64 MiB preallocation; actual
  process, kernel-object and retained-reference overhead still requires measurement.

### cgroup v2 and single-binding wiring increment

The unified hierarchy uses task->cgroups->dfl_cgrp; v1 retains memory CSS matching.
Each root records its hierarchy. Mixed v1/v2 roots in one instance are rejected to
avoid first-match ambiguity for the same task. The local 5.10 v2 fixture passed
104 exact-file checks including 40-level descendants, frozen-task mapping checks,
VMA capacity rejection/recovery and expected gaps. Native UDS
fixtures passed 16 checks each for v1/v2 registration, actual-FD levels,
idempotent IDs, version rejection, release and no fake binding after rejection.
This is not successful production UDS apply/recovery acceptance; ACS hierarchy
and boot parameters were unchanged.

The SecCore long-lived FD keeper experiment has been removed; Sight owns real
references and recovery. Six lifecycle decision regressions cover new-ID version
replacement and old-detach isolation; complete preflight/recovery still block
production apply. Rules/boundaries and retained references are independently
bounded at 4096, control metadata at 512 KiB, and the trusted UDS entry at eight
concurrent requests. There is no 64 MiB preallocation. A pending-save lock on the
directory Python fixture remains unresolved; it was not bypassed.

### Mapping preflight and verified-object takeover

The 5.10 mapping iterator rejects partial caller PID namespaces, failed kernel
reads, over-budget or inconsistent counts, invalid protection masks and empty
explicit inspection sets. v1 uses PF_FROZEN; v2 checks the task frozen bit and
cgroup completion flag. Frozen v2 tasks with no unsafe mappings pass the detector;
existing protected mappings still fail. A detector pass is not a freeze lease
held through production commit; native read/write apply remains blocked.

The private-bpffs takeover fixture passed 27 checks, including rejection of
non-private pins without changing kernel state. Opening existing links
verifies the relocated program and its map references without clearing policies.
Restore rejects mismatched transactions/generations and missing or wrong file
allocation identities, leaves kernel state unchanged, and retains protection when
the old Sight holder exits after the new holder has acquired references. This is
not persistent runtime metadata or proof of an unprotected crash-gap-free restart;
`pinned_restart_recovery` remains false. The two-pass program-info query resets
unrequested buffer lengths to avoid an EFAULT on 5.10.

### Nonfreezing admission and enforcer-process retention

This stage does not freeze business tasks and covers enforcer-worker restart only,
not the whole sidecar or holder exit. With AGENTSIGHT_CGROUP_CONFIG set, a Sight
holder owns the single execution core; the enforcer worker uses the original UDS
and forwards requests over a parent-child socketpair. FD3 validates the same-UID
parent and socket type. Lost, timed-out or mismatched replies are indeterminate,
not a reason to create a blank engine. Business rejection keeps the channel usable.
A private lock rejects duplicate holders before kernel initialization. Worker
spawn failures retry within a budget; holder death terminates its worker to avoid
an orphan endpoint claiming protection.

The v1/v2 fixtures passed 22 checks each for registration/release retention after
worker SIGKILL/SIGINT, partial external requests, business rejection, duplicates,
forged worker mode and holder death. The additive enforcer_restart_recovery field
defaults to false and is true only in holder mode; pinned_restart_recovery remains
false. These tests do not validate successful apply or active-policy recovery.

The target 5.10 BTF lacks a task_vma iterator, and the live single-VMA helper probe
is rejected by the verifier with unknown func bpf_find_vma#180. A helper enum is
not runtime support. Unlocked mm->mmap/vm_next scanning remains diagnostic;
complete nonfreezing mapping admission is unverified. Native read/write apply
returns unsupported_environment with an explicit mapping-admission failure.
Exact-file deletion is checked separately because existing mappings do not delete
entries; neither request bits nor file ranges are silently narrowed.

The idle debug pair reports approximately 13.3 MiB combined RSS and 5.9 MiB PSS;
five maps report 839680 bytes_memlock in total. These are a synthetic snapshot and
map accounting, not total BPF physical overhead or an ACS/full-capacity guarantee.
The 64 MiB memlock ceiling does not preallocate that memory.

### Native exact-file deletion lifecycle

Policies consisting only of exact-file deletion targets, without exclusions, now
pass operation-specific admission. Existing mappings cannot perform directory
entry deletion; real file identity and deletion hooks still require verification.
Read/write and directory requests are rejected as a whole, leaving previous
protection unchanged. This blocks new LSM authorizations after commit and does not
revoke operations already authorized before commit.

The v1/v2 native UDS fixtures passed 61 checks each on 5.10. They cover real
apply/enforced responses, deletion EPERM, read/write and non-target allows,
failed-update retention, new binding IDs, old detach isolation, lost-reply
reconciliation, 40-level descendants, active-policy worker restart and explicit
detach/release. Tested io_uring UNLINKAT completions, including IOSQE_ASYNC and
after worker restart, deny protected files and allow the synthetic control.
This is not all asynchronous operations or the complete read/write/ACS feature.
Capabilities expose exact_file_delete_protection=true only in holder mode, with
file_read_protection/ordinary_write_protection=false; restart_recovery remains
scoped to the enforcer worker, not the whole holder or sidecar.

Restricted UID0 holders with only BPF/PERFMON and NoNewPrivs=1 passed the same 61
checks each for v1/v2, without SYS_ADMIN/SYS_PTRACE. The two-capability configuration
still failed loading with 64 MiB memlock on this shared test kernel; inheriting an
unlimited ceiling passed. This is an experimental resource condition, not a
production default, preallocation, or proof that 64 MiB is sufficient. The
fixture permits SIGHT_NATIVE_MINIMAL_CAPS=1 and SIGHT_NATIVE_MEMLOCK_BYTES=unlimited
for that explicit comparison only.

### Native directory deletion and exact-name exclusions

Directory deletion now uses the native UDS and runtime tree matching, not static
enumeration of future files. Existing subtree exclusions retain directory objects.
Exact-name exclusions use the parent allocation identity plus name, cover a new
inode at that name, and do not exempt same-inode aliases or all descendants of an
excluded directory entry. Overlapping targets remain deny-first. Root/ancestor
anchors prevent target tasks from relocating the entire protected tree by
renaming or removing its ancestors. Cross-mount paths, symlinks and unavailable
exclusion parents still reject explicitly.

The current 5.10 native directory fixtures passed 38 checks each for v1/v2,
including new files, name/subtree exclusions, overlap, asynchronous UNLINKAT,
failed-update retention, replacement, old-detach isolation, active worker restart
and explicit detach. Queries verify the real cgroup control file and active kernel
generation. An O_PATH directory survives rmdir; neither nlink nor a cached status
proves READY. Destroying the target root returned degraded in the live fixture.

A new names map has 288-byte keys; tree values grow from 16 to 24 bytes to retain
ancestor anchors. Old pins reject incompatible ABI without clearing/rebuilding.
The earlier 47-check directory component report and five-map memory snapshot are
historical, not current-layout completeness or memory evidence.
directory_tree_delete_protection distinguishes deletion-only support; full
directory_tree/read/write capabilities remain false. Nonfreezing read/write
mapping admission remains incomplete, not all gaps resolved. Whole-sidecar
recovery stays outside this stage.

### Boundaries and ownership

**Remaining AgentSight work:** complete exclusion/mount-view classification;
preexisting-map preflight; published protocol/coordinator/provider authentication;
pinned restart recovery and safe garbage collection; complete violation audit;
container destruction/recreation verification and packaging. An unpinned preview
unloads when dropped; kernel pins alone do not establish complete daemon-exit continuity. Mapping stores through a
shared writable mapping created before apply still succeed; this was reproduced
by writing a byte and checking the file. Replacement inodes require a new policy.
Asynchronous io_uring/AIO and syscall-complete mediation are unverified.

**ACS assessment inputs:** actual same-kernel placement; trusted container-to-v1
memory identities and complete hierarchy view; target file FDs or authorized
resolution; active BPF-LSM/BTF and hook availability; allowed enforcer capabilities,
memlock/seccomp; actual cgroup migration/delegation and lifecycle notifications;
management isolation. Writable external migration was reproduced to leave scope.
Customer capability reduction, a read-only cgroup mount, shared PID, v2 migration
and enabling BPF-LSM are not silently imposed by this component. Missing ACS
conditions must be reported, not replaced by synthetic IDs or binding success.

### Source validation

From `src/agentsight/`, with native Linux, readable kernel BTF, clang, bpftool and
libbpf build dependencies:

```bash
cargo test -p agentsight-enforcer -p agentsight-enforcement-protocol --features cgroup-file-guard --locked --offline
cargo build -p agentsight-enforcer --bins --example cgroup_file_guard --features cgroup-file-guard --locked --offline
sudo python3 crates/agentsight-enforcer/tests/cgroup_file_guard_live.py target/debug/examples/cgroup_file_guard
sudo python3 crates/agentsight-enforcer/tests/cgroup_holder_live.py target/debug/agentsight-enforcer
sudo python3 crates/agentsight-enforcer/tests/cgroup_holder_live.py target/debug/agentsight-enforcer --v2
sudo python3 crates/agentsight-enforcer/tests/cgroup_delete_native_live.py target/debug/agentsight-enforcer
sudo python3 crates/agentsight-enforcer/tests/cgroup_delete_native_live.py target/debug/agentsight-enforcer --v2
sudo python3 crates/agentsight-enforcer/tests/cgroup_directory_native_live.py target/debug/agentsight-enforcer
sudo python3 crates/agentsight-enforcer/tests/cgroup_directory_native_live.py target/debug/agentsight-enforcer --v2
```

Rebuild that feature-specific binary before live tests. Do not concurrently build
without the feature into the same output path. The holder fixture stops/kills only
its own processes to test process-level retention; customer tasks are unchanged.

The deletion fixture additionally needs cc to compile its bounded io_uring probe.
The live fixture requires an enabled v1 memory mount and BPF-LSM, permission to
create isolated cgroups/namespace workers and sufficient memlock. It creates only
random test cgroups and synthetic files under `/data`, stops its owned processes
and unloads its non-pinned hooks; test files and empty cgroups are retained. It
never replaces existing AgentSight services or pins. It is not an ACS deployment
command; the example's generated identities are test-only.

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
