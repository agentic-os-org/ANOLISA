# AW architecture boundaries

[中文版](../zh/architecture-boundaries.md)

The internal Adapter library compiles with AW; concrete Providers connect through
a process protocol. AW owns runtime integration and Provider configuration;
component owners build their backends, and distribution selects and packages them.

## Lifecycle ownership

The caller that starts the Agent owns its lifecycle. `aw run` may supervise
the child it launches within the selected launch contract. An SDK, plugin or
`--sdk-pid` attachment owns its registration, callbacks and resources. A
`tool.before` denial applies to one dispatch. A `tool.after` replacement
controls delivery of one result. Neither grants authority to terminate a Run,
close a session or refuse future work in the host process.

The native `aw run` launcher prepares the selected Provider steps and attaches
a live child to its service instance before releasing the child to execute the
Agent. It owns terminal handoff, signals and cleanup of the process group.
Native Hook readiness and required effect adoption are checked at the
framework's startup and execution boundaries.

An application using `--sdk-pid` publishes a cooperative listener from its
own process. The CLI requests attachment on the management socket. The SDK
confirms its PID and start ticks on the semantic socket, acknowledges its
installed routes and opens task scopes under the same instance. The
application retains control of startup, scheduling and shutdown. Once
admitted, both modes use the same Host, Provider and audit chain.

See the [service endpoints](runtime/local-service.md#endpoints) and
[Provider identity contract](../../../../../docs/developer-guide/en/aw/providers/protocol.md#identity).

Every attachment must respect five boundaries.

1. Keep native startup available. Report invalid configuration or failed
   installation to the installer. Never advertise Ready without working hooks.
2. Keep faults local. Skip failed observation, deny an unverifiable required
   action before execution and withhold an unchecked protected result. Return
   a safe native tool error so the model can continue. Never replay a tool.
3. Admit independent work. Retire or quarantine the affected AW binding.
   Keep ownership of outstanding work and credentials until drain is confirmed.
   An AW release error must not disable the worker.
4. Preserve native cancellation, exceptions, completed replies and shutdown.
   Cleanup diagnostics must not replace the native outcome.
5. Recover within the host's capabilities. Bound discovery and cleanup and
   avoid a fresh connection wait on every request. SDK workers that support
   reattachment use their controller to adopt a recovered registration at
   the next safe task boundary without restarting. The independent
   [Hermes Gateway plugin](adapters/hermes-adapter.md) cannot reattach. If a
   registration receipt is lost, quarantine the uncertain binding, reconcile
   ownership and restart that Gateway before installing a new attachment.

The adapter maps native names and delivers native decisions. Use both event
and step selectors to decide whether to open a tool event. Match qualified
selectors against the native name. A matching shadow can open the event.
Once open, preserve the full callback order so the Service can evaluate the
policy and finish the event. Only a matching enforcing check can restrict
dispatch or delivery. In particular, observing a call for an after hook
must leave the framework free to prepare its arguments.

Use the admitted task snapshot to identify unaffected tools. A previous task's
selectors cannot authorize disclosure after a policy change. When protection
is configured but the current policy is unknown, refuse the affected operation
locally. Text can continue if no input check applies. Explicit input checks
still govern admission of that submission.

Check the actual native publication channels, including streaming, persisted
results and error paths. If a framework cannot prevent disclosure or represent
a local refusal, reject unsupported protection at installation or before
dispatch. Document any narrower guarantees in its adapter contract. An
explicit unprotected fallback can expose native content and must be identified
as such.

Exercise loss before attachment, during execution and during release. Verify
side effects, stream and model content, the next tool, an independent request,
native cancellation and recovery. Test in-process reattachment where supported.
For the independent Gateway, verify isolation, reconciliation and restart.
Use synthetic data and log only the failed stage and error category.

## Directories and ownership

```text
ANOLISA/
├── src/aw/                         # Virtual workspace: ten framework crates
│   ├── Cargo.toml / Cargo.lock
│   ├── crates/
│   │   ├── aw-adapter/
│   │   │   ├── src/                # Dialects, catalog, native validation and replies
│   │   │   └── native/             # Python / JavaScript bridge assets
│   │   ├── aw-contracts/           # src/ (including source.rs, hook_plan.rs), schemas/, tests/
│   │   ├── aw-config/              # Configuration and static validation
│   │   ├── aw-provider/            # Common Provider protocol and view contracts
│   │   ├── aw-exec/                # Bounded process execution
│   │   ├── aw-host/                # Provider preparation and invocation
│   │   ├── aw-core/                # Hook policy admission, Source resolver, PreparedRoutes compilation, Plan API and Journal
│   │   ├── aw-cli/                 # Unified aw command frontend
│   │   ├── aw-service/             # Client, service and runtime state
│   │   └── aw-package/             # AW extension management and config editing
│   ├── tests/                     # Regression matrix, native inventory and shared checks
│   └── scripts/                   # Unified gate
├── providers/                     # Independent concrete Provider collaboration
│   ├── ask/                       # Shell approval
│   ├── agent-sec-core/            # Own workspace, lockfile, source and tests
│   └── tokenless/                 # Own workspace, lockfile, source and tests
├── src/agent-sec-core/            # Security engine and public product interfaces
├── src/tokenless/                 # Compression engine and public product interfaces
└── distribution/                  # Product installation and composition
    └── packaging/aw/              # Build/package scripts and concrete Provider templates
```

`providers/` accepts first-party and community implementations. External
repositories and other implementation languages are also supported. The Rust
implementations use the `aw-provider-ask`, `aw-provider-sec-core` and
`aw-provider-tokenless` package and binary names. AW has neither normal nor
development dependencies on them.

Short-policy parsing and deterministic expansion belong to `aw-config`; native
Shell/result declarations belong to `aw-adapter`; `aw-cli` combines them with a
generated deployment binding. Concrete Provider versions, programs and backend
locations remain distribution or deployment inputs, so framework crates do not
depend on Provider implementations.

## Adapter and service interfaces

`aw-cli` owns the unified `aw` command. The standalone `aw-package` executable
has been removed; the Rust crate remains.
It directly calls `aw-package` for local Provider management and offline
editing. File verification and transactions stay in its private `store` module;
runtime leases belong to `aw-exec`. Product installation remains the distributor
or native manager responsibility. `make -C src/aw build` builds the AW CLI, while
`make -C distribution aw-packages VERSION=0.2.4 COMPONENTS='core sec-core tokenless' OUTPUT="$PWD/target/aw-packages"` invokes ordinary build/package scripts in
`distribution/packaging/aw/`. Independent backend delivery and configuration
defaults belong to distribution. `aw-service` provides
the client and service as a library. Libraries do not depend on `aw-cli`.
Both launcher and service use `aw-adapter`, which does not depend on service,
Host or CLI internals.

Local AW extension installation uses `aw install --prefix ... --bundle ...`; native Hook
registration uses `aw connect --config ... --agent ...`. Mixed installation
and native-registration arguments fail before mutation. Local packages use
`package.json` and declare the Provider protocol; `manifest.json` and core/backend
bundles are rejected. This path does not fetch URLs, invoke a native package manager or
activate a Provider. Installed Providers also connect directly through
`transport.argv` without an AW package record; RPM-owned files retain RPM ownership.

| Interface or state | Ownership |
| --- | --- |
| `NativeOptions`, `InstallOptions` | Typed options passed after CLI argument parsing |
| `NativeContext` | Target, instance ID and working directory only, for native normalization |
| `LaunchPlan`, `Readiness` | Adapter returns registration; launcher executes and waits for readiness |
| `LaunchFiles`, cancellation flag | Launcher supplies file access and cancellation, retaining directory and process ownership |
| `Client`, full `Binding`, wire types, `HookBinding` | Remain in service and CLI; Adapter owns no connection or RPC state |
| Native association, completion phases and replies | Adapter interprets native fields and returns comparison data or replies; CLI writes output and handles exit |
| `RouteOptions`, `PreparedRoutes` | Adapter dialects supply declarative `RouteOptions` to `aw-core::routes::compile`; Service caches immutable `PreparedRoutes` snapshots on each `Instance` and task `Scope` |
| Instances, events, claims, budgets, cancellation, audit | Service retains state and enforces constraints |

Qoder ordering requirements, Hermes observation/transform phases, OpenClaw
post-replacement observation and framework source aliases belong to the Adapter.
Standard resident Source profile fallback in `reload::resident_supported`
requires a catalog-registered adapter (`aw_adapter::select`) so unknown adapters
fail early at registration (`registration_adapter_unsupported`) until the Source
SPI takes over callback normalization.
The service retains initial snapshots, digest checks and once-only invocation.
Raw native bytes are corroborated through the service-supplied strict JSON
decoder; a callback's `verified: true` is never accepted as evidence.

The runtime path remains `aw-service → aw-host → aw-exec → Provider`. The Adapter
converts results into native replies for the Agent to adopt. The service reuses
`aw-core::FileJournal` without entering the Core plan API. Native permission,
security denial, PreTool fresh-call requirements and PostTool authorized text-slot
rules remain unchanged.

## Schema ownership and evolution

The architecture overview's [schema ownership](architecture.md#schema-ownership)
section defines contract ownership, supported-version evolution and relocation
requirements. Use its Registry and inventory-test references for the active
schema list.

## Component owners and the OS distributor

`providers/` is a source collaboration space; each component owns its build and
release. The target is for each first-party Provider to build, test and release
outside ANOLISA using only pinned public AW libraries for its AW integration.
Its owner manages third-party and backend dependencies. Providers must not depend
on service internals, another Provider's source or the complete OS source tree.

| Role | Responsibility and deliverables |
| --- | --- |
| AW maintainer | Public SDK, process protocol, compatibility tests and version compatibility boundaries |
| Provider owner | Implementation, contract tests, pinned dependencies, versioned artifacts, backend requirements and installation instructions |
| OS distributor | Version selection, source and checksum verification, composition testing, installation and upgrades |
| Third-party implementer | An executable using the public process protocol, configured through YAML; language and repository are independent choices |

The OS distributor consumes component artifacts without owning their internal
implementation. Bundled backend dependencies enter distribution validation;
externally installed Providers integrate through their public contract. The SDK
is a source interface, while JSON/stdio is the runtime boundary. This does not
promise a stable Rust binary ABI.

### Independent delivery

The Providers own independent workspaces, lockfiles and test entrypoints.
The bundled implementations still use repository-local AW SDK paths, and
Tokenless composition tests reference the sec-core Provider. Out-of-tree builds
for these implementations still require published, pinned SDK packages.

Integration builds select and test framework, Provider and backend versions
together. Provider bundles declare their own IDs and versions; the AW extension
API requires the process protocol, not matching AW core package records.
Core and backend installation remains outside AW's Provider management API.

## Regression boundary

Run `python3 src/aw/scripts/check.py` from the repository root. It checks formatting,
Clippy, locked tests and rustdoc for the framework and each Provider workspace, then validates their
combined runnable inventory, capability matrix and Python/JavaScript digest vectors.
Missing Provider workspaces, reverse dependencies, missing matrix cases, ignored
required tests and invalid source layout must fail.

Adapter unit tests move with their implementation. Service, CLI and Provider
composition tests retain budget, cancellation, security and compression coverage.
Native bridge assets keep their bytes; only references move. Real SDK/CLI and
Tokenless/RTK acceptance remain separate integration checks; passing the daily
gate does not certify those native boundaries.

See the [architecture overview](architecture.md)
for dependencies and source entrypoints, and [Contributing](../../../CONTRIBUTING.md)
for native acceptance boundaries.
