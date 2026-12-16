# SkillSec phase-one migration

[中文版](SKILL_SEC_PHASE_ONE_zh.md)

SkillSec separates Skill scanning, content authentication, version storage and activation inside
one `asc-capability-skill-sec` crate. `SkillSecService` coordinates these modules in the
system daemon. This document records the migration contract, implementation batches and Linux
acceptance boundaries. The current contract does not support key rotation and uses the system
`managedSkillDirs` configuration as its only persisted discovery set. Earlier dated rotation and
private-registry acceptance results below are historical, not current capability claims.

The current Rust CLI entry point is `agent-sec-cli skillsec`. `skill-ledger` remains a
compatibility alias for the same command tree, request parameters, output and exit codes.
This naming transition does not change `action.skill_sec`, audit event types, capability IDs,
environment variables or persistent data. Existing Hook callers remain compatible. CLI contract
tests cover both spellings; the core workflow and discovery process tests use `skillsec`.

## Delivery and acceptance

The core migration and Agent Hook integration are separate PRs. This PR covers the Rust core,
public Action Runtime audit lifecycle, daemon, CLI, SkillFS and Linux deployment. Agent Hook
implementations, capability views, Hook defaults and real Agent acceptance belong to the next PR.
Consumer request/response fixtures establish an interface contract, not successful Agent integration.
Phase-two policy integration is outside this PR.
The table records implemented batches and their earlier checks; it does not establish complete
V1 parity. The four reviewed migration corrections and their current validation are recorded below.

| Batch | Responsibility | Implementation | Acceptance required before the next batch |
| --- | --- | --- | --- |
| 1 | Types, canonical identity, system keys, Integrity | Linux capability tests passed | Signature/tamper/replay checks, key permissions, source/snapshot path rules |
| 2 | Scanner and analyze | Linux capability tests passed | V1 result comparison, selection/aliases, incomplete coverage, errors, no Ledger writes |
| 3 | Ledger and Service | Linux capability tests passed | Versions, fill-in/force, snapshots, export, serialization, changes during scan |
| 4 | Activation | Linux capability tests passed | Decisions, active/pending/hidden, rollback, publish failure and startup reconcile |
| 5 | daemon, CLI and audit | Runtime and source-installed validation passed | Real CLI requests, outputs/exit codes, peer identity, audit, deadlines, admin rotation, consumer fixtures |
| 6 | SkillFS | Real Linux IPC and FUSE validation passed | One socket, authenticated notify/resolver, no downgrade, real FUSE effects, ordinary IPC regression |
| 7 | Deployment | Source/RPM/systemd validation passed | Source/RPM installation, root systemd service, local non-root callers, complete core workflow |

Each batch is one independently compiling logical commit with its tests and documentation.
Failures introduced by a batch are fixed in that commit. Linux tests are required; macOS formatting
or manifest inspection does not establish build or runtime acceptance.

## Shared execution and OTel alignment

The current fixed main baseline is `e60de761e9acb01a14990cb09272cbe75c08d1bd`, including
PII integration and offline RPM build support. Library crates use `v2/crates/asc-*/`, and the
seven business commits are retained. The process composes Code Scan, PII and SkillSec into
one ActionService and shared Finalizer; central PII rules and SkillSec configuration are loaded
independently. Earlier Linux/RPM results below remain bound to their recorded revisions.

```text
CLI / RPC -> Handler -> ActionService -> ActionRuntime -> SkillSecExecutor -> SkillSecService
SkillFS notify -> authenticated queue / worker -> ActionService
Configured ordinary Skills -> startup discovery / same worker -> ActionService
Startup scan -------------------------------> ActionService
```

`asc-action-types` owns the shared command, canonical identity and decision types. Invocation input
contains only a command and a server-injected caller UID. Physical roots, handles and keys remain
inside the capability. Handler decodes and projects responses; Executor selects and resolves roots
through a narrow `SkillEnvironment` port before Service performs the existing domain transitions.
An unavailable authenticated mapping never falls back to the visible FUSE tree. The existing
unavailable-root representation preserves per-Skill errors in aggregate operations.

The daemon composition root owns one Service, the executors, projectors, runtimes and shared
Finalizer. SkillFS lives in `asc-daemon::skillfs`, using the existing dispatcher/session ports.
Startup prepares resolver and queue resources, registers ActionService, starts the daemon-owned
worker, then opens the socket. The worker performs bounded discovery and scanning in
its background thread even without SkillFS. The Executor retains resolver/health resources, not the worker.
Configuration, private-state or bridge initialization and worker-start failures prevent admission.
The worker uses normal per-Skill operations, including their existing rollback recovery; failures
are diagnosed while other items continue. Startup coverage
comes from configuration discovery; it is not supplemented by a private history registry.

Ordinary requests use main's top-level OTel carrier, compatibility labels and request scope.
UID/GID/PID come from kernel credentials; Agent baggage is correlation metadata, never authority.
Each dequeued notification or startup recovery item starts a fresh daemon Context. Scan, activation
and Busy retries remain separate invocations. Runtime finalizes an unexpected execution failure once
before returning `InvokeError`; entries do not emit a second terminal record. Analyze remains
Ledger-read-only while producing invocation audit. Audit, telemetry and diagnostics share the public
Finalizer, with the existing telemetry field allowlist and independent output-failure handling.

SkillFS keeps its HMAC/notify wire contract. Authentication is selected before ordinary dispatch and
retains its bounded five-second exchange; the SkillSec execution override remains 60 seconds by
default, capped at 120 seconds. Other methods retain their configured limits. Shutdown stops UDS
admission and drains requests, joins the SkillSec worker (65 seconds) and PAP (30 seconds) in parallel, then closes
the outer runtime, durable sinks and OTel. Waiting notifications are recovered from configured Skills
on restart; this is not a durable queue or an exactly-once guarantee.

Backing mounts are cloned while detached, made private through `/proc/self/fd`, then published with
`move_mount`. This protects copies received by an already running daemon from later in-place FUSE
over-mounts. The daemon gains no mount capability. Unsupported/denied operations fail closed.
The backing-propagation regression and real FUSE verification passed on the Linux test machine.

## Current migration corrections

Run `skillsec-four-fixes-20260929` validates the four independently confirmed findings on original
PR head `0d252302a3de428508998ae3acc13422a2afcc22` and the fixed main baseline above. The Linux
environment is Alibaba Cloud Linux 4.0.4, Python 3.11.6 and Rust 1.93.1. Candidate 3 archive SHA-256
is `46f165bcac690850ee33966eba18d11eea10d487e568b3b4822bd2acefad5669`.
Subsequent overlays only fix test syntax and simplify a worker test fixture; their hashes and
focused reruns are retained with the run. No production behavior changes after this candidate.

| Finding | Correction and validation |
| --- | --- |
| P1: Unicode I matching | Fixed static rules explicitly retain Python's I/i/İ/ı equivalence, including ranges and negative assertions, without changing input bytes. All 91 V1 scanner/analyze fixtures pass, including 41 new cases. Service and real CLI tests confirm deny, preserved snapshots and no unsafe new activation. |
| P2: findings cleanup | CLI adds `findingsDeleted`/`findingsDeleteError` before its single JSON output. Real UID1001 tests preserve committed certification and exit 0 on cleanup failure; success, retained input and rejected requests are covered. |
| P2: read-only system batches | Batch/init share an FD-relative daemon write-access preflight limited to authorized host-backed direct children of the two system defaults. Real EROFS mount tests verify skip, no metadata, writable-root controls and strict explicit/out-of-scope/non-default failures. |
| P2: ordinary startup scanning | The daemon owns the existing worker independently of SkillFS. Shared discovery feeds configured and registered authorized Skills into its existing ActionService scan/activate loop. Real no-SkillFS restart tests cover changed, new, risky and unchanged Skills; a blocked-scan unit test verifies nonblocking startup and tracked shutdown. |

- Final V2 formatting, strict workspace/all-targets Clippy, rustdoc and three architecture checks
  pass. The complete `cargo test --workspace --locked --no-fail-fast` run reports **951 passed,
  1 failed, 3 ignored**. The sole failure remains main's unchanged event-log root-DAC fixture;
  a reduced-DAC rerun executes that one test and passes. The original failed command is retained.
- The new ignored EROFS Rust regression separately executes **1/1** on native Linux in a private
  mount namespace. Other ignored tests are not counted as executed. Final test-only overlays pass
  the CLI cleanup regression and all three worker tests without changing production code.
- Release build, isolated source installation and layout checks pass. The installed core/public
  suite reports **898 passed, 38 skipped, 0 failed**, covering SkillSec, Code Scan, PII, PAP and IPC.
  The initial debug/concurrent E2E attempt reports 93 passed/3 failed; the corrected release setup
  supplies its shared daemon and all three pass in the full rerun. No product deadline is changed.
- Real root in-place and UID65534 FUSE topologies pass authentication, activation and daemon-only
  restart with an unchanged SkillFS PID. Root cases also verify notify-to-scan, block/rollback
  exposed bytes, invalid UID/key/plaintext rejection and resolver-unavailable refusal.

The four reported findings are corrected; these targeted cases do not claim all possible Python/Rust
regex equivalence or real Agent execution. Native RPM installation and the unchanged full SkillFS
workspace are not repeated in this run. Hook and phase-two scope remain deferred.
If an earlier PR candidate produced unsafe pass/warn records, updating the daemon does not rewrite
that history. Force-rescan affected current content with `--force --scanners static-scanner` and
inspect older activation candidates; use existing block/version decisions where isolation is needed.
Front-matter scanning changes what the existing static scanner examines without changing signed
content, so Ledger reuse does not automatically rescan Skills certified before rollout. Release must
schedule `--force --scanners static-scanner` rescan for existing certified Skills and inspect their
older activation candidates; unchanged records do not cover front matter until rescanned.

## Historical scope validation


Run `skillsec-scope-20260929` validates the managed-directory correction on the current fixed
baseline, using Alibaba Cloud Linux 4.0.4, Python 3.11.6 and Rust 1.93.1. Tested candidate 5 has
archive SHA-256 `225304fa34af7a9c7b8d02cdfc11da1621644d4bb6d2cc7a1afc60889b4862c5`.
Reorganizing its corrections into the seven original commits produced code head `2b101a9b`
with an identical tree; subsequent acceptance-record and CI fixture edits do not change product code.

- V2 formatting, strict workspace/all-targets Clippy and rustdoc passed. The complete root
  workspace test command reported **949 passed, 1 failed, 2 ignored**. The unchanged main
  event-log DAC fixture is the sole failure; its reduced-DAC rerun executed one test and passed.
  The original full command remains recorded as failed.
- Seven scope regressions and real CLI requests from root and UID 1001 passed: exact, `/*`,
  `/**`, dynamic children, hidden/symlink exclusion, all-or-nothing batch rejection before side
  effects, restart with stale registration, and interrupted-rotation authorization boundaries.
- Fresh release source installation, the packaging check and installed core/public-capability
  suite passed: **898 passed, 38 skipped**. Coverage includes SkillSec CLI, PII, Code Scan, PAP
  and ordinary IPC. Skips cover 36 Python rule-source cases, one existing Code Scan telemetry
  case and one unconfigured LLM case; no Agent Hook deployment is included.
- All seven commits independently passed `cargo check --workspace --all-targets --locked`;
  commits six and seven also passed the SkillFS equivalent, for nine successful build gates.
- Real FUSE verified root in-place and UID 65534 mounts, public socket mode, authenticated
  resolution, activation, and daemon-only restart with the SkillFS PID unchanged. Root cases
  additionally verified mutation-to-notify-to-scan, block/rollback exposed bytes, rejection of
  wrong UID/key/plaintext, and refusal to fall back when the resolver is unavailable.

Independent review accepted the directory-scope correction and found the four discrepancies
corrected in the current run above. The original Unicode evidence established signed pass and
activation publication, not observed Agent execution. The RPM CI fixture authorizes only its
isolated pytest base directory. This scope run did not repeat native RPM installation or the
unchanged full SkillFS workspace suite; its results are historical evidence for that revision.

## Historical Linux acceptance (after PII integration)

Run `skillsec-ready-20260928` validates code head `72d50d82b5d4cde2d9d5fd5ef36620e291e3c8c6`
on baseline `08e6be80c86ab3d41e9081967f37afcbdd59b197`. The environment is Alibaba Cloud Linux 4.0.4, Python 3.11.6,
V2 Rust 1.93.1 and SkillFS Rust 1.86.0. Evidence binds source trees, patch equivalence, installed
binaries and CI artifact hashes; prior revisions are not substituted for this acceptance.

- V2 formatting, strict workspace/all-targets Clippy and rustdoc passed. The full root workspace
  rerun reported **942 passed, 1 failed and 2 ignored**. The sole failure is the unchanged main
  event-log DAC permission fixture; it passes without DAC override. The root command remains
  recorded as failed. All seven commits independently compiled, with SkillFS also checked at
  commits six and seven (nine successful gates).
- Source release installation and independent fresh CI RPM installation each passed the complete
  installed-only suite: **1,204 passed, 45 skipped**. The same daemon handles PII with a custom
  central rule, Code Scan and SkillSec, with separate audit records and read-only analyze behavior.
  Existing PII Hook subprocess fixtures are covered; this does not enable or validate real Agents.
- SkillFS formatting, strict Clippy, rustdoc and workspace tests passed: **1,620 reported passes,
  8 ignored**. Native FUSE smoke separately verified managed worker/supervisor recovery and cleanup.
  Root and ordinary-user integration passed HMAC/resolver, notify-to-activation and daemon-only
  restart with the SkillFS PID unchanged; root cases also covered block/rollback and rejection of
  invalid identity, key and plaintext. Guarded workspace counts are not all real FUSE executions.
- Native systemd lifecycle and UID1001 operations on synthetic HOME, temporary and shared Skill
  roots passed, including private export ownership, non-admin rotation rejection, retained trust
  and audit after restart. Source installation retained operator configuration and isolated V1 units.
- The exact RPM comes from CI run `36421070474`, artifact `10970226616`; package integrity checks
  passed. Its CI installed suite also passed **1,204 tests, 45 skipped**, and the complete V2 job
  succeeded. CLI RPM SHA-256:
  `857bb0420111553061e0c2ce9c875a5117ca268eef2837a7f5e82ab7348fcbec`.
- PR CI `Test agent-sec-core` passed at this code head, including the two previously failing CLI
  Clippy checks and subsequent V2 Rust tests. Boxing the internal startup configuration and
  extracting unchanged UID parsing resolved those checks without changing the CLI contract.

Failed setup attempts remain in the run evidence: an overly private run-owned build directory and
missing container tools were corrected before complete reruns. Agent Hook migration, real Agent/model
acceptance and phase-two policy remain separate work; historical rollback evidence is retained below.

## Historical Linux acceptance (before PII integration)

Run `skillsec-d-20260928` uses Alibaba Cloud Linux 4.0.4, Python 3.11.6, Rust 1.93.1 for V2
and Rust 1.86.0 for SkillFS. Source starts at `8e3f1a0b`, with acceptance fixes attributed to their
original commits. The verified code head is `87113892a7729ec1403c69face98f25d43b29081`;
subsequent changes update only these paired acceptance documents. The run records retain exact
patches, source trees, binaries, commands and logs.

- V2 formatting, strict Clippy and rustdoc passed. The root workspace run reported 892 passed,
  one failed and two ignored. The sole failure is the existing event-log chmod fixture: root's
  DAC capability defeats its expected rename error. It fails identically on fixed main; the same
  head test passes without DAC override. This is not a fully green root workspace command.
- Source release installation and the installed CLI/daemon suite passed: 953 passed, 45 skipped.
  Ordinary-user export, key-rotation denial, audit and core Skill operations passed separately.
  A migrated CLI path acquired stderr's lock before producing successful output and could stall
  behind the diagnostic worker. Removing that eager lock restores main's output pattern; the
  existing blocked-pipe test now also covers SkillSec, with its original timeout unchanged.
- SkillFS workspace checks passed: 1,619 reported passes and eight ignored tests. Guarded tests
  were then run with real FUSE: 28 targets returned success, reporting 507 passes and one ignored.
  Three environment guards and the ignored in-place backing-root test were verified separately.
  Counts include overlapping coverage and must not be added as unique tests. The backing-propagation
  regression passed explicitly.
- Root in-place and ordinary-user FUSE mounts passed notification, scan/activation, block/rollback,
  invalid HMAC/peer/plaintext rejection and resolver failure without fallback. Both recovered
  edits made while only the daemon was stopped; SkillFS kept the same PID. A historical rollback
  decision remains eligible after clearing only the latest decision, matching V1 behavior.
- Native systemd lifecycle passed, including restart, drain, the 75-second forced-stop deadline
  and start limiting. Ordinary users operated synthetic HOME, temporary and system Skill roots
  under the shipped capability restrictions; mounted-volume behavior was exercised in FUSE tests.
- Exact CI RPMs from `8e3f1a0b` passed installation and 952 installed tests (46 skipped), plus an
  isolated V1 to V2 to matching-V1 package/configuration/state restore. These RPM results precede
  the CLI lock fix. The replacement RPM from code head `87113892` and CI run `36387153042`
  passed both CI (953 passed, 45 skipped) and independent fresh-install test-machine acceptance
  (953 passed, 45 skipped), including the blocked-stderr and cross-UID regressions. The CLI RPM
  SHA-256 is `69797d1a9dbba14f3ff6d3a5f29f01d4f7b86ce20a083b81a6a1b402e64308b4`.

All seven commits passed independent V2 workspace/all-targets compilation; SkillFS also passed at
commits six and seven (nine checks). Agent Hooks, real Agent/model acceptance and phase-two policy
integration remain excluded. The earlier unrelated setup-uv post-cache failure was not changed;
the replacement V2 RPM job completed successfully. Failed attempts and their source identities
remain in the run evidence.

## Preserved business capabilities

| Capability | V1 source oracle | Owner/batch |
| --- | --- | --- |
| Initialize, status, scanner inventory | `core/status.py`, `config.py`, `cli.py` | Service/CLI, 3 and 5 |
| Built-in scan and read-only analyze | `scanner/skill_code_scanner.py`, `scanner/builtins/cisco_static/`, `analyze.py` | Scanner, 2 |
| External findings certification | `scanner/parsers.py`, `core/certifier.py` | Scanner/Ledger, 2 and 3 |
| Signatures and file hashes | `signing/`, `models/manifest.py`, `core/file_hasher.py` | Integrity, 1 |
| Version history, fill-in, force, snapshots | `core/certifier.py`, `core/version_chain.py` | Ledger/Service, 3 |
| Check and audit, including snapshot verification | `core/checker.py`, `core/auditor.py` | Integrity/Ledger, 3 |
| Show, export, rollback, decisions and clear | `core/decision.py`, `core/exposure.py` | Ledger/Activation, 3 and 4 |
| Resolver, activation publication, background change processing | `core/live_root.py`, `core/resolver.py`, `activation_policy.py` and daemon SkillFS integration | Activation/daemon, 4 and 6 |

Paths in this table are relative to `agent-sec-cli/src/agent_sec_cli/skill_ledger/`.
V1 source supplies the behavioral oracle, never a Rust runtime fallback.
The six integrity states remain `none`, `pass`, `warn`, `deny`, `drifted` and `tampered`; execution
errors and activation state are separate. The `skill-ledger` CLI business entry and required
consumer fields, results and exit codes remain migration acceptance requirements.

## Approved compatibility changes

1. **Trust and storage:** the daemon owns one system signing key, independent of caller HOME and
   passphrases. New keys use private PKCS#8 storage, not the V1 encrypted-seed/keyring layout.
   V1 records and keys are not imported. A missing initial key can be created atomically; corrupt
   or unsafe existing keys produce an error and are never silently replaced.
2. **Manifest:** the supported signed-record format is `version: 2` and includes
   `canonicalSkillDir`. The canonical absolute source identity, rather than a leaf name or resolved
   backing-directory name, is covered by the signature. Canonical JSON recursively sorts keys,
   uses compact UTF-8, excludes `manifestHash` and `signature`, and is hashed with SHA-256. Ed25519
   signs the UTF-8 `sha256:<hex>` hash string. This is a new record contract, not a claim of V1
   byte compatibility. SkillFS protocol versions are independent and remain unchanged.
3. **Key lifetime:** system-key initialization is idempotent; V2 does not support key rotation.
   `rotate-keys` and `init --force-keys` remain recognizable inputs but fail before side effects.
   No rotation transaction or compatibility handling for the unreleased private registry is kept.
4. **Authorization:** by default every local caller may operate every managed Skill, and
   managed-directory configuration bounds the managed set rather than acting as an ownership ACL.
   The opt-in `ownershipIsolation` setting described below adds per-object ownership; it is off by
   default. Arbitrary bytes cannot be submitted to a generic signing endpoint.
5. **Runtime:** one root daemon is the sole writer; the Rust CLI calls the daemon and does not
   invoke Python Ledger or execute a local fallback. Agent Hooks remain unchanged in this PR.

## Integrity boundary in batch one

`SkillIdentity` validates an expanded absolute lexical path. It rejects ambiguous separators,
dot/parent traversal, NUL and non-UTF-8 paths. Physical I/O resolution remains separate so a SkillFS
live directory and its canonical source can share the same identity and later the same write lock.
Hashing requires an explicitly resolved physical root and does not implicitly follow symlink
components. Source enumeration skips `.git`, `.skill-meta`, symlinks and special files; snapshot
verification rejects those entries. Descriptor-relative opens prevent entries being replaced with
symlinks between enumeration and reading. File metadata is checked across hashing. This alone does
not prove a consistent scan: batch three must scan and snapshot the same staged content, then check
the live tree again before committing.

The signing directory must already exist, be service-owned and inaccessible to other users.
Keys must be private regular files with one link; loading rejects symlinks, hard links, invalid
owners, oversized input and invalid PKCS#8. Initialization uses an exclusive temporary file, file
sync, no-replace rename and directory sync, so racing first-time initialization does not replace
the winner's key. Signature verification checks record invariants, canonical identity, hash,
algorithm, current fingerprint and Ed25519 signature before trusting file hashes or decisions.

The batch-one integration suite is
`v2/crates/asc-capability-skill-sec/tests/integrity.rs`.
Its `fixtures/integrity.json` uses a public synthetic seed (bytes 0 through 31), Python standard
JSON/SHA-256 canonicalization and OpenSSL Ed25519 signing. The Rust test must verify that external
signature and reproduce the same hash/signature, including recursive metadata ordering and Unicode.
Other cases cover changed signed fields, cross-Skill and cross-key replay, unsafe keys, concurrent
initialization, ambiguous identities and source/snapshot entry handling.

## Planned orchestration and recovery

Service owns per-Skill serialization from reading old state through publication. Scanner supplies
findings; Integrity authenticates content and records; Ledger stores versions/snapshots and exports;
Activation selects and publishes the exposure. Transport owns authenticated caller identity and
protocol parsing; it does not duplicate domain transitions. Public Runtime/Finalizer/Sink receives
an explicit safe audit projection separate from the full business result.

Persistence uses single-file atomic replacement, rollback backups and startup reconciliation.
Committed Ledger state, selected activation and observed SkillFS effect remain distinct results.
No multi-file transaction engine, durable job queue or exactly-once promise is introduced.

SkillFS will use the public V2 socket. Its endpoint permission checks will accept the system socket
layout while preserving trusted ownership, actual peer identity and HMAC secret checks. First-frame
dispatch will distinguish ordinary V2 requests from the existing HMAC exchange. Only the legacy
notify contract is adapted; other V1 RPC methods are not enabled by that adapter.

For `init`, `scan` and `certify`, Service owns argument validation and the subsequent key operation.
Executor delegates these commands through the public runtime; invalid scanner names, and invalid
findings for certification, fail before key creation. Public Service and standalone
Scanner entries validate their inputs. Internal per-Skill scans consume explicit selections without
repeating name validation, including when a baseline processes multiple Skills.

Key initialization is serialized and checks the existing key before creating a missing one;
per-Skill mutations retain their own lock. Key permissions and content identity are still checked
at use time. There is no key-replacement generation lock or rotation fence.

## Rollback boundary

Batch one has no daemon registration, installation change or live migration side effect. Reverting
the crate and workspace registration removes it. For the completed migration, retain V1 state
separately when replacing deployment; V1 cannot consume V2 manifests or system keys. A deployment
rollback must restore its matching state and configuration, never mix both writers on one Ledger.

## Scanner boundary in batch two

`ScannerRegistry` runs `code-scanner` and `static-scanner` in process, in that order. Code Scan
reuses the V2 capability for Python, shell and recognized suffixless shebangs. Static Scan embeds
the existing ten rules and checks metadata, links, hidden/credential-like files, binary assets and
undeclared networking. A symlink contributes a finding; its target bytes are never scanned.
Registered custom scanners remain import-only, as in V1; `cli`/`api` metadata never executes a
caller-supplied command in the root daemon. Findings-array import retains unknown evidence fields
and returns visible normalization warnings. Retired scanner names are rejected on new input.

`analyze` is independent of keys and managed registration and never writes a Ledger. Complete
`pass`/`warn`/`deny` analyses return exit 0. Incomplete coverage returns `error` and exit 1; invalid
root/manifest inputs return exit 2. A consumed deadline is an execution timeout. Physical source,
HOME and configured temporary/XDG roots are redacted from nested analysis evidence. The later CLI
adapter must expand user paths before sending its absolute request.

The V1 analyze limits (2,000 regular files, 50 MiB total, directory depth 32) also bound built-in
Ledger scans; exceeding them fails the scan rather than certifying a partial inventory. Per-file
limits remain 1 MiB for Code Scan and configurable `maxFileBytes` (default 1,000,000) for Static
Scan. Front-matter decoding is bounded before metadata construction and preserves V1 unquoted
booleans, duplicate-key replacement and ordinary anchors/merges: input and expanded scalar content
are limited to 8 MiB each, depth to 32 and expanded nodes to 10,000, rejecting recursive or
excessive metadata. A single 8 MiB UTF-8 scan-input budget is shared by decoded metadata values,
contiguous comment regions and the raw fallback. Decoded values and contiguous comment regions
outside YAML scalar token spans are scanned as separate segments, deduplicated per rule so a
multiline expression cannot join unrelated fields; the body is scanned independently. Parser
rejection or crossing a bound emits `skill-frontmatter-invalid` at line 1 with bounded raw fallback
while the body still scans, and remains a completed `warn` analysis (`coverage_complete: true`,
exit 0). Syntax diagnostic text is normalized, while limit messages and evidence match across
implementations. These resource limits protect the shared daemon. Scanner diagnostic wording may
change with the implementation language; rule identifiers, risk levels, evidence and coverage
outcomes remain the tested business contract.

Inventory stops on the first limit and retains at most 20,000 enumerated names across the tree,
including directories, links and special files. Excluded directories count as one name and are not
traversed. Limit metadata reports the observed prefix with `truncated: true`, not a full-tree total.
Analyze checks for a regular `SKILL.md` before traversal on the same directory descriptor; signing,
content comparisons and rollback reject incomplete inventories. Quoted or explicitly string-tagged
YAML `<<` keys remain ordinary keys, including aliases to those keys; only merge keys combine maps.

`tests/reference_scanners.py` freezes V1 results with source revision and SHA-256 file hashes into
`tests/fixtures/scanners.json`. Its 98 cases compare both built-ins and analyze, including false
positive suppression, Unicode, metadata, symlinks, excluded directories, incomplete coverage and
the shared parser contract for scalar/comment token boundaries, recursive or expanding aliases,
complex keys, binary and unknown tags. Only elapsed time, engine version and language/platform
diagnostic wording are normalized; risk results and evidence are compared. Rust tests also cover
scanner selection, disabled/import-only entries, parser fallback, aliases, invalid input, resource
limits, deadlines and absence of state writes. Fixture generation is a developer tool; the deployed
Rust binary never invokes Python.


## Ledger and Service boundary in batch three

`SkillSecService` owns one lock per canonical Skill identity, shared by direct and resolved
paths. Unused lock entries are discarded. Successful scan/certify operations remember canonical
exact roots in the active system configuration, not in a second private registry, and never discover
siblings from a user-selected parent.
Business roots cannot be inside `.skill-meta`, including authenticated physical mappings; internal
snapshot verification does not use this business-root entry point.

Scan captures at most 2,000 regular files / 50 MiB / 10,000 directories / depth 32, excluding `.git` and `.skill-meta`.
It scans a private staging tree, retains original symlink classifications for static findings,
and rechecks live bytes, ordinary executable bits, directories, links and root identity after
the temporary snapshot is written and verified, immediately before publication. Snapshots retain empty directories and strip setuid/setgid bits. A new snapshot is
published before its signed version record and `latest.json`; each file uses an exclusive temporary
file, fsync and atomic rename. An interrupted multi-file publication is detectable. Reconciliation
and rollback orchestration are delivered in batch four, not claimed by this batch.

Unchanged content reuses only a fully authenticated latest/version/snapshot tuple. Fill-in adds
missing scanners; force replaces scanner results on the same version. Drift or tampering creates
a new version linked to the newest fully verified predecessor. Both JSON and snapshot names reserve
version slots, while an unauthenticated high number cannot force a numbering jump. `check` compares
live hashes against the newest authenticated record without requiring snapshots. `audit` verifies
parent signatures and optionally snapshots; unauthenticated records cannot supply public metadata.
Without any Ledger artifacts, `check` returns `none` and an empty `audit` succeeds even before key
initialization. These read-only queries do not create a key or Ledger; existing artifacts still
require authentication.

Configuration persistence follows successful processing, including an unchanged-content no-op.
A persistence failure appends a warning without discarding findings or blocking activation; retrying
`scan` can complete the save. Existing `managedSkillDirs` patterns need no duplicate ordinary entry;
mapped Skills always persist a canonical exact entry for resolver-based startup discovery. No durable
discovery queue or registry-based recovery for undiscoverable roots is promised. Per-Skill rollback
recovery and its validation order are unchanged.

Export reads an authenticated snapshot and writes `snapshot/`, `manifest.json` and `findings.json`.
The caller must first create an empty, caller-owned output directory outside Skill/state roots;
peer UID, directory type and write permissions are checked by the service. No destination parent
is created as root, and no symlink or existing destination file is followed or truncated. Newly
created export files and directories are assigned to the authenticated caller so they can edit and
remove the export. Snapshot and ledger storage remain daemon-owned. The
`active` selector and rollback decision flow are added with Activation in batch four.

`tests/reference_ledger.py` records ten V1 workflows with source hashes. The Rust tests compare
business statuses, version IDs, scanner merging, file counts, drift lists and audit verdicts.
Keys, manifest format and signatures intentionally differ between V1 and V2. Additional tests
cover parallel certification, alias serialization, deadline expiry, staged-content mutation,
missing/forged artifacts, safe export and exact registration. No daemon or Hook interface is
registered by this batch.


## Activation boundary in batch four

Service now supplies `decide`, `clear_decision`, `show`, `activate`, `rollback` and `backups`. Scan and certify
publish activation before releasing the same Skill lock. `allow`, `always_allow`, `block` and
`rollback` retain V1 selection rules; only `always_allow` inherits into a new content version.
`active` exports the selected authenticated snapshot. `show` is read-only and keeps latest/active,
source consistency, findings and bounded review messages separate.

Publication writes the minimal schema-1 `activation.json` and directory xattr consumed by SkillFS.
It exposes a verified snapshot, a safe pending-review stub, or a null target for an explicit block.
The pending stub preserves the directory name as a YAML string, escaping characters that YAML
treats as line breaks or rejects when literal; its description and review instructions remain fixed.
`contractWritten`, `activationXattr.written` and `activationPending` distinguish committed business
state from incomplete publication. An xattr failure never undoes a signed decision; activation or
startup reconcile retries it. This is publication evidence, not proof of an observed FUSE effect.

Rollback scans a captured trusted snapshot, backs up the current tree, then records a private
per-Skill recovery intent before replacing source content. The backup retains nested metadata directories and link text without
following targets; special files and excessive trees fail before replacement. Signed snapshots
still exclude links and privileged executable bits. A prepared intent does not undo later edits.
After replacement begins, failure before the matching signed version restores the backup; after
the version is committed, reconcile repairs latest without undoing that commit. Recovery verifies
backup hashes/link text and refuses damaged backups. Backups are retained until an operator
explicitly removes them: `backups` lists retained copies and deletes only the exact
`rollback-<64 hex>` names passed to `--remove`, refusing the copy named by a live recovery intent.
No automatic count- or age-based deletion exists.
Startup reconciliation also repairs authenticated version/latest splits only with a valid snapshot,
removes abandoned internal temporary entries, and republishes selection. There is no automatic
history retention policy or generic transaction engine.

`tests/reference_activation.py` freezes twelve source-pinned V1 workflows. The Rust suite compares
selection, manual decisions, fallback, drift, rollback, export and show explanations. Linux-specific
tests cover actual xattr bytes, file/xattr split failure, rollback commit failure, interrupted source
replacement (including missing SKILL.md), damaged backups and committed-intent recovery. The daemon
startup loop and real SkillFS consumer are integrated in subsequent batches.

## Daemon, CLI and audit boundary in batch five

`action.skill_sec` accepts a closed `command` enum. This is the approved V2 replacement for the
previous candidate `action.skill_ledger`; it does not enable generic action dispatch or legacy V1
RPC envelopes. Results contain `success`, `exitCode`, `error`, `errorType` and the business `data`.
The Rust `skill-ledger` CLI prints the business object and uses the explicit exit code. It never
reads the daemon key, executes Python, or scans locally. Client-side path expansion, findings-file
reading/deletion and export-directory creation run with the caller's own permissions.

Supported commands are `init`, `check`, `analyze`, `scan`, `certify`, `status`, `audit`,
`list-scanners`, `decide`, `show`, `export`, publication retry `activate`, and explicit rollback
backup cleanup `backups`.
`init --no-baseline` creates only keys. `init --force-keys` and `rotate-keys` return unsupported
before CLI discovery or server-side root resolution; RPC returns `NotImplementedError` and exit 1.
The retired `init-keys` and per-user `--passphrase` are not part of the system-key contract.
`scan`, `certify` and `decide` create the initial key when absent, but never replace a corrupt current key.
`check` returns exit 1 for deny/tampered/error; scan/certify and complete analyze return exit 0 for
completed risk results. An incomplete analyze returns 1 and invalid analyze input returns 2.
A committed scan/decision can return exit 0 with `activation.activationPending=true`; callers must
inspect that field before claiming publication or a live FUSE effect.

The process uses `/run/agent-sec-core/daemon.sock`, overridden by `--socket` or a nonempty
`AGENT_SEC_DAEMON_SOCKET`. A service-owned 0700/0750/0755 runtime directory and private flock file
protect singleton/stale-socket handling; only a verified owned socket returning connection refused
is removable. The runnable process uses mode 0666 while embedded service defaults remain 0600.
These focused lifecycle changes align with the open system-service proposal #3217 at `5d2ff1f`;
they do not imply that proposal has merged or that its service identity is adopted.

Root-owned `/etc/agent-sec/skillsec.json` (or `--skillsec-config`) configures `stateDir`,
`managedSkillDirs`, `enableDefaultSkillDirs`, `ownershipIsolation`, scanner overrides and parsers.
The default state is
`/var/lib/agent-sec/skillsec`, owned by root with mode 0700; the current key remains 0600.
No user config, history or keyring is imported. `managedSkillDirs` retains exact, terminal `/*`
and terminal `/**` forms. It is parsed separately from exact request identities; no additional
`allowedSkillRoots` configuration is introduced. Recursive discovery includes its root if that
root has `SKILL.md`, skips hidden descendants, refuses symlink traversal and expands on each
aggregate request so new children do not require a restart. Paths are absolute; no HOME expansion.

The Executor rejects caller paths outside default/configured patterns or authenticated SkillFS mounts
before physical resolution and business side effects. All commands share this boundary, including
analyze, export, background work and ordinary startup reconcile. Aggregate discovery combines
default/configured patterns; caller inputs do not expand authority. One out-of-range caller path
rejects the whole batch before processing any Skill. Empty `check/scan --all` remains an execution
failure without creating keys. Explicit caller input is bounded to 1024 roots. Status uses the same
configuration independently of caller HOME. Exact mounted entries go directly through the
authenticated resolver; configured mount trees are not walked through FUSE.

Successful scan/certify/no-op processing remembers paths in the actual daemon configuration file,
preserving unrelated settings and safe file permissions. A saved exact path is ordinary authorization,
including after its SkillFS mount is removed or default-directory discovery is disabled; administrators
must remove the saved entry and restart the daemon to revoke it.
A save error appends to business `warnings` without hiding scan findings or activation results.
Startup, status and aggregate requests share this one configured discovery set.

Default scope is enabled by `enableDefaultSkillDirs` (also true when omitted). Daemon startup
reads local `/etc/passwd` homes and adds the system and standard user patterns documented in the
[V2 guide](../../../../docs/user-guide/en/agent-sec-core/skillsec-v2.md#system-configuration-and-trust).
No caller environment or CLI discovery participates. Default-only discovery is bounded to 10,000
entries and 1,024 additional Skills; explicit patterns remain intact. Per-directory failures retain
discoveries with `discoveryErrors` and a failed outcome. Account/configuration changes require a restart.

`managed-skills.json` and `key-rotation.json` are not read, written, detected, migrated or deleted.
There is no key-rotation transaction, restart replay or previous-key fallback. Existing single-Skill
rollback intents and verification remain in place. Startup recovers only roots found by current
configuration; a missing or otherwise undiscoverable root needs an explicit authorized retry once
it is available again. Recovery runs through the public Action Runtime, and one failed Skill does
not disable unrelated daemon methods.

The public Finalizer/Sink receives controlled command, counts, verdict/status, version and execution
failure class. `result.verdict` retains the V1 command-specific verdict and worst-result batch
projection; non-judgment operations do not manufacture a security verdict. It excludes raw findings, code, imported evidence, manual reasons, paths and key
bytes. Full business results remain available to the client. Two concurrent SkillSec requests
bound content-capture memory; busy returns a visible failure. SkillSec defaults to 60 seconds,
with `timeoutMs`/CLI `--timeout-ms` bounded to 120 seconds on the server. Other methods retain their
configured dispatch deadline. Requests are never retried automatically. A response above 3 MiB
returns `ResponseTooLarge` with `operationMayHaveCommitted=true`; no data is silently truncated and
no committed mutation is undone. Findings import is bounded to 2 MiB.

`v2/fixtures/skillsec/consumer.json` records normal, risk, uninitialized, timeout, execution-error,
incomplete-activation, degraded backup listing for corrupt or foreign rollback intents, and the
corresponding removal refusal examples. CLI rendering tests consume these examples; runtime and real
CLI tests independently exercise execution, caller identity, unsupported rotation and safe audit. They do not
establish Agent Hook integration or SkillFS effects. Historical batch-five acceptance (before the current alignment) passed strict
workspace Clippy, all workspace tests and rustdoc. The cross-UID CLI workflow runs with normal
root DAC permissions; other permission-sensitive cases retain reduced DAC. A separate daemon
binary and CLI completed 25 operations, including restart, rotation, ordinary-user export, PAP,
Code Scan and safe public audit.

A rollback performed by the root daemon restores regular files and directories to the source
Skill directory owner, so its ordinary user can continue editing. Snapshot privilege bits remain
stripped. The cross-UID CLI workflow verifies rollback followed by a real user write.

## Opt-in ownership isolation

`ownershipIsolation` is a root-owned configuration flag, default `false`. When enabled the daemon
attributes each Skill object to a filesystem owner, and only that owner or the trusted administrator
(`uid 0`) may read private details or change state. `status` reports `configured` and `enforced`
from the same configuration. The daemon `Settings` parse rejects unknown keys, so a binary that
cannot enforce isolation refuses to start under an isolating configuration; explicitly downgrading
remains the administrator's decision to write.

For ordinary directories the owner is the physical directory's `st_uid`. For authenticated SkillFS
mounts the owner is the mount's authenticated `peer_uid`; directory mode bits do not widen that
authority, and one authenticated UID per mount is supported. The Executor pins the resolved object
(`dev`, `ino`) at authorization time and later operations go through the same pinned handle, so a
replaced directory or changed owner invalidates the earlier decision and is re-authorized by the
new object on the next request. A former mount path that became an ordinary directory is authorized
by that directory's filesystem owner. A mount view without an authenticated owner fails closed.

Private details and state changes (`analyze`, `scan`, `export`, `show`, `audit`, `decide`,
`activate`, rollback, backup listing and cleanup, and `certify`) require the owner or the trusted
administrator. Administrator-authorized shared scope — enabled managed and default non-mount
patterns — additionally allows a non-owner whose effective Linux permissions permit reading the
Skill: ancestor traversal and target read/search are evaluated through mode bits including resolved
supplementary groups, or a POSIX access ACL with kernel masking semantics. Such a caller receives
only a minimal `check`/`status` verdict (`canonicalSkillDir`, `skillName`, `status`), never private
versions, findings or decisions.

Aggregate results are filtered per Skill. An explicitly requested unauthorized Skill fails the
request with a permission error; unauthorized Skills reached only through discovery are silently
omitted, and per-directory discovery diagnostics are not returned to non-administrators so batch
output cannot disclose another account's paths. Every uncertainty — an unreadable ancestor, an
unparseable or inconsistent ACL, or an owner mismatch — denies access.

## Batch six: SkillFS boundary

`asc-daemon::skillfs` owns the compatibility adapter. The generic socket service only adds
an optional connection-local session port and retains buffered bytes between frames. The normal
V2 envelope remains closed to unknown fields. Authenticated sessions accept only
`skill_ledger.skillfs_notify_change`; they cannot dispatch PAP or arbitrary V1 methods.

The existing four-frame HMAC handshake, string `authVersion="1"`, separate client/server domains,
raw payload plus `auth.frame` tag, and notify schema version 2 are retained. The daemon bounds a
session to four incoming frames, 64 KiB per frame and five seconds after the initial frame. Invalid
proofs close the connection without plaintext fallback. A verified business response is signed,
including rejected notifications. `accepted`, `queued` and `coalesced` describe in-memory work;
metadata-only `.skill-meta` notifications are acknowledged with `ignored=true`.
Coalesced work retains `queued=true`. The V1 `skill` summary, metadata-only `reason`,
daemon-generated `request_id`, `stdout/stderr/exit_code` and structured error fields are retained.
An unexpected worker exit closes admission and reports unhealthy status until daemon restart.

The authenticated SkillFS client accepts its existing private endpoint or a root-owned parent
mode `0755` plus socket mode `0666`. It verifies ancestor ownership, symlinks, writable parents,
endpoint type/owner and the connected kernel UID before the HMAC handshake. The HMAC key remains
an owner-only `0600` regular file. Public socket access does not change PAP authorization or make
unsupported key rotation available. All local users may operate managed Skills under the phase-one
access contract.

The root-owned `--skillsec-config` file accepts the optional binding below. Paths must be
absolute and normalized. One mount's canonical/live roots may be identical for an ordinary
non-in-place mount; otherwise they must be disjoint. Prefixes belonging to different mounts cannot
overlap. The daemon and each SkillFS
process receive private copies of the same raw HMAC secret. This secret is separate from
`stateDir/signing-key.pk8`; user HOME does not select the HMAC key.

```json
{
  "stateDir": "/var/lib/agent-sec/skillsec",
  "managedSkillDirs": ["/home/alice/.openclaw/skills/demo"],
  "skillfs": {
    "authKeyFile": "/etc/agent-sec/skillfs-hmac.key",
    "mounts": [{
      "controlSocket": "/run/user/1000/skillfs/control.sock",
      "canonicalRoot": "/home/alice/.openclaw/skills",
      "liveRoot": "/home/alice/.openclaw/live-skills",
      "peerUid": 1000
    }]
  }
}
```

The control endpoint stays private: configured peer UID, owner-only parent/socket, kernel peer
verification and the existing control HMAC domains. Each read-only `skill.resolveLiveSource`
response must match both configured prefixes, the exact relative Skill ID and `shared_path`.
Source/live aliases map to one canonical lock identity. The returned device/inode is checked when
opening the backing directory and again inside the service boundary. Failed resolution inside a
configured mount never falls back to reading the FUSE view. Aggregate commands retain per-Skill
mapping failures; `status` still returns key readiness. `show` authenticates existing Ledger state and
reports its risk even for mapped Skills; remembering a path does not bypass validation.

One worker coalesces notifications per canonical Skill with a 500 ms debounce and a two-second
maximum delay under continuous edits. It invokes public Action Runtime scan, then activation even
if scan fails or is a no-op. Only `Busy`, which proves execution was not admitted, is retried
within the execution deadline; unknown post-commit failures are not replayed. Each operation has a
30-second budget. Failures remain visible in the audit, stderr and `status`'s `skillfs` counters.
Shutdown stops queue admission and waits for the current pair of bounded operations.

The daemon-owned worker discovers Skills from enabled default directories and current
exact/`/*`/`/**` configuration. It also schedules exact configured mount Skills without requiring SkillFS
to restart. Discovery uses the same bounded
no-symlink traversal as RPC, skips mount subtrees and passes exact mount roots directly to the resolver.
Per-Skill recovery remains part of processing; no separate registry supplies missing roots. The deduplicated startup list
feeds the same scan/activation loop; slow scans do not delay socket admission. Live notifications allow up to 256
pending distinct Skills, and queue overflow returns a signed rejection. This is an explicit Rust
resource bound beyond the unbounded Python pending map; it is not durable acceptance. Mount
startup notifications cover newly discovered Skills. There is no persistent event queue or replay
of original notification order.

Batch-six tests cover frozen SkillFS HMAC vectors, coalesced wire frames, wrong keys and payload
MACs, plaintext rejection, source/live identity, false resolver mappings, replaced backing
inodes, daemon startup rescan, activation after scan errors and normal V2 calls. The synthetic
resolver tests establish the IPC contract. Historical acceptance (before the current alignment) additionally passed V2 workspace gates,
SkillFS workspace tests with targeted retries under the existing tests' environment assumptions,
and the repository's real FUSE smoke. The root in-place mount and UID-1001 ordinary mount each
completed 25 real daemon/SkillFS operations, including authenticated notify/resolver, publication,
invalid identity/key/plaintext rejection and daemon-only restart recovery. SkillFS Clippy used the
repository's pinned Rust 1.86; V2 used Rust 1.93.1. These are core/FUSE results, not Agent Hook or
installed-systemd acceptance.

## Batch seven: deployment boundary

V2 `install-core-v2` installs the Rust binaries, root system unit and initial private configuration.
The V2 RPM shares the binary and system-unit installation targets and uses systemd system-service
scriptlets. V1 retains its original user unit. Neither source installation nor the unit enables
Agent Hooks or imports V1 state. Existing operator settings survive source reinstallation and RPM
upgrade (`%config(noreplace)`). The signing key is created by a business operation, not installation.

The system unit owns `/run/agent-sec-core` (0755), `/var/lib/agent-sec/skillsec` (0700) and
`/var/log/agent-sec` (0700), with umask 0077. It runs as root with only DAC override, CHOWN and
FOWNER capabilities, `NoNewPrivileges`, `SystemCallFilter=@system-service`, native syscall
architecture, `MemoryDenyWriteExecute` and kernel protections. HOME, `/tmp`, system Skill roots
and shared mounts remain accessible because these are supported content locations. The daemon
does not receive SYS_ADMIN. A systemd test container's separate namespace-management capability
is a test-runtime requirement, not part of the product service's capability set.

The V2 CLI RPM no longer depends on Python, GPG or loongshield; unchanged Hook packages retain
their own dependencies. The full repository RPM recipe still builds those plugin packages and
the sandbox. Its OpenClaw build dependency requires Node.js 22.14 or later; V2 CI uses Node 22.
`V2_CARGO_TARGET_DIR` allows a task-owned cache while preserving the real release-build path.

`tests/packaging/test-skillsec-install.sh` checks real built binaries in a temporary DESTDIR,
configuration preservation, absence of automatic activation/key creation and V1 unit isolation.
The installed Python V2 E2E fixtures isolate daemon state/audit and exercise ordinary-UID PAP
denial against a root process. These checks remain distinct from actual systemd lifecycle and
real FUSE evidence. The
[core guide](../../../../docs/user-guide/en/agent-sec-core/skillsec-v2.md) gives
source/RPM commands, shared-volume requirements and state-matched upgrade/rollback instructions.

Historical delivery acceptance (before the current alignment) passed on Alibaba Cloud Linux 4, x86_64. After alignment with the upstream system daemon, the
source-installed suite passed 914 tests, with 38 skips including the unavailable system manager.
The RPM suite passed 914 tests with 37 skips; its corrected systemd lifecycle case passed separately,
for 915 unique installed cases. Both exclude two real-model cases. The other skips concern
source-only rule inventory/metadata and telemetry;
SkillSec, PAP and daemon lifecycle cases ran. Python Ledger was unavailable to these suites.
The repository recipe produced the RPMs, and DNF installed the core and Skill resources with
normal dependency checks. This is repository-built artifact evidence, not a GitHub CI result.

The unchanged product unit completed 45 operations under actual PID 1 systemd 255. Its effective
and bounding capabilities were exactly CHOWN, DAC_OVERRIDE and FOWNER, with `NoNewPrivileges`.
UID 1001 managed private HOME, `/tmp`, system and shared-volume Skills; rollback remained editable,
rotation stayed root-only, restart retained trust, and public audit omitted sensitive details.
Twelve package lifecycle checks passed: reinstallation retained configuration, removal saved
modified configuration and retained the private key, and restoration preserved trust and package
verification. This verifies V2 package recovery, not a V1 downgrade or Agent Hook integration.

The system-manager fixture also verifies the shipped 75-second forced-stop deadline and startup
rate limit. It uses the selected executable in place because `/run` may be noexec, injects a
non-terminating stop signal only in the isolated test unit, and checks actual admission rejection
instead of a distribution-specific `Result` string. Earlier failed fixture attempts remain recorded.

## Hook follow-up

The follow-up keeps the `skill-ledger` command and capability IDs, host languages, matching rules,
policy defaults and enablement. It changes daemon-owned initialization and validation of command-specific results. Cosh receives
a 10-second host deadline for sequential initialization (3 seconds) and querying (5 seconds). It does not introduce a shared Hook framework or a second policy layer.
The [user guide](../../../../docs/user-guide/en/agent-sec-core/skillsec-v2.md#agent-hook-integration)
defines the six adapters' behavior and execution-error boundaries.

The work is delivered as four logical commits: initialization; result handling; real Rust CLI/daemon
contracts; documentation and acceptance records. Native-host acceptance is separate.
Tests accompany each code change. The contract
suite is `tests/v2/e2e/test_skillsec_hook_contracts.py`; its recorder execs the real Rust CLI without
replacing output. Source and installed-asset layouts run separately. Installed mode fails when a
plugin asset is absent and is wired into `make test-e2e-rpm-v2`. Running that mode on staged source
assets proves their installed layout, not that an RPM was built or installed.

Validation status for this follow-up is recorded below; earlier core/RPM evidence is not reused as
proof of the new adapters. Native-host approval, tool blocking and model behavior require a separate
real-host run. Disabling `SKILL_LEDGER_HOOK_ENABLED` is a temporary operational bypass; restoring a
previous plugin restores its previous behavior but cannot import V1 trust into V2.

### Current Hook baseline (2026-09-30)

The four Hook commits now follow merged core PR #3295 on main `5e811c459`. Product and test
revision `6227e1772` passed fresh basic acceptance on Alinux 4 x86_64, Python 3.11.6,
Node.js 22.23.0 and Rust 1.93.1. The Rust CLI and daemon were rebuilt into a new target directory.

| Check | Result |
| --- | --- |
| Python Hook adapters, including Hermes | 373 passed |
| Capability environment view | 178 passed, 1 existing native-extension check skipped |
| OpenClaw build and complete unit suite | Build passed, 204 tests passed |
| Startup, restart and Skill-state subset | 48 passed |
| Real Rust CLI/daemon Hook contracts | 112 source + 112 installed passed |
| Installed Cosh direct execution | 15 passed |
| Shared V2 E2E | 420 passed |
| Raw packaging | Passed |

Main now scans authorized ordinary Skills during startup. The contract fixture waits for a real
startup activation audit event before creating its test Skill; restart waits for both Skills.
A separate empty-scope daemon tests uninitialized keys, and audit assertions use Hook subprocess
PIDs to exclude background calls. This changes test setup only and preserves production startup
behavior. Installed assets were built from source; these results do not claim RPM installation
or native Agent/model acceptance. Subsequent documentation changes do not alter tested code.

```text
CLI SHA-256:    10f983c4ae63130105510d23a33d887aaf3c8aa0ed5bf756553fca98f7ef1e86
Daemon SHA-256: f623b214408ff333af87ab17fef826b2adbd5851443a855a5c15232f295747cc
```

The following records are historical and are not used as proof for this baseline.

### Historical Hook validation records

The four Hook commits are aligned to core baseline `0d252302`, preserving offline build flags,
RPM dependencies and daemon startup/exit tests. Fresh basic acceptance of code revision `687d2e5d8`
passed on Alinux 4 x86_64 with Python 3.11.6, Node.js 22.23.0 and Rust 1.93.1:

| Check | Result |
| --- | --- |
| Python Hook adapters, including Hermes | 373 passed |
| Capability environment view | 178 passed, 1 existing native-extension check skipped |
| OpenClaw build and complete unit suite | Build passed, 204 tests passed |
| Installed Cosh direct execution | 15 passed |
| Real Rust CLI/daemon Hook contracts | 112 source + 112 installed passed |
| Shared V2 E2E | 420 passed |
| Raw packaging | Passed |

The CLI and daemon were rebuilt from an empty target directory. Installed-layout tests used
source-built assets, not an RPM. The managed-directory regression now expects a scope error and
verifies the existing Hook error policy without metadata or registration writes. The Cosh test
reads the installed manifest and simulates 2-second initialization plus a 3.4-second query;
independent mutation review confirms 5 seconds fails while 10 seconds returns the expected `ask`.
The original four scope-test failures and missing container `cmp` dependency remain recorded;
after correcting the test contract and installing that test dependency, all checks above passed.
Real Agent/model acceptance remains deferred by the user. Subsequent evidence-only documentation
updates do not change the tested product or test files.

```text
CLI SHA-256:    a020cd6eeb85dce879b67256c1043aa3f8af27ec905097ec17ddc0671fba26e4
Daemon SHA-256: e8baaa547d58c63764e8270785d60e62b8499fc30455302ccff0864f2fca6def
```

The following `72d50d82` results are historical evidence, not proof for the new baseline.

On Alinux 4 x86_64, Python 3.11.6 and Node.js 22.23.0, an isolated container passed
373 targeted Python tests, 175 OpenClaw unit tests and the OpenClaw TypeScript build.
The 112 real-backend Hook contracts passed both with source assets and with source-built assets
installed at the package paths. Both runs used the same freshly rebuilt core at `72d50d82`:

```text
CLI SHA-256:    1b8f56588478e99a8537278171b53df56ea236f660fb5aff23f9804fb5cda0f0
Daemon SHA-256: bef6f9e3694ce9c35c9cf28d65fe392aaa0c4515410e0c0ef99a3f55c3b9b3d6
```

Run from `src/agent-sec-core` on Linux with an isolated root daemon environment, real binaries
on `PATH` and compiled plugin assets:

```sh
SKILLSEC_HOOK_LAYOUT=source python3 -m pytest -q tests/v2/e2e/test_skillsec_hook_contracts.py
SKILLSEC_HOOK_LAYOUT=installed python3 -m pytest -q tests/v2/e2e/test_skillsec_hook_contracts.py
```

The shared `tests/v2/e2e` regression also passed all 415 cases. Its first run had two harness
configuration failures (missing external daemon and private build `TMPDIR` inherited by a
cross-UID test); rerunning with the CI-style isolated daemon and container `/tmp` passed without
product changes. Naming, bilingual tree parity and relative-link checks passed.

The legacy Qwen direct-Hook E2E file also passed all six cases with the current Python V1 source.
Its audit assertion now covers both idempotent initialization and the subsequent exposure query;
this is backward-compatibility evidence, not native Qwen acceptance.

Native-host acceptance is **not complete**. A Qwen startup auto-update modified the shared host
installation from 0.19.9 to 0.24.6 before any behavior request. Native acceptance and shared-installation restoration are deferred by the user; this run covers
basic acceptance only. The incident remains a test-control violation, not a SkillSec product verdict.
The prepared offline recovery restores the official 0.19.9 package and Linux optional dependencies;
there is no pre-update full-tree hash to prove byte-for-byte restoration. A clean native run must
disable automatic updates and protect shared installation paths before restarting the hosts.
The independent container contracts remain separate from this interrupted native pilot.
