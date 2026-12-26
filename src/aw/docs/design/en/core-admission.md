# Core Hook policy admission

[中文版](../zh/core-admission.md)

[Design index](README.md) · [Architecture](architecture.md)

`aw_core::admission` owns Hook policy admission rules, admitted plan types and
target-specific requirements supplied by `aw_config::requirements`. It binds configuration parsing, the exact-byte
SHA-256 revision, the target Agent, trusted Adapter capabilities and admitted
Hook steps into immutable Core types while exposing rule helpers for
callers that already hold a validated `aw_config::Configuration`.

Production Hook preparation in `crates/aw-service/src/runtime.rs` and
`crates/aw-host/src/lib.rs` runs through this API via the sequence
`AdmissionEngine::preflight → Host::discover → AdmissionEngine::admit → Host::from_admitted`.
`Host::prepare` delegates to the same pipeline for standalone callers, while
native Hook event execution continues along `Adapter → Service → Host → aw-exec → Provider`.

## Admission stages and types

`AdmissionEngine` compiles the bundled `aw-config` schema once and exposes preflight and evidence admission alongside direct `Configuration` helpers.

| Stage | Entry | Input | Output |
| --- | --- | --- | --- |
| Static preflight | `AdmissionEngine::preflight` / `admission::preflight` | Raw configuration bytes (or validated `Configuration`), target name, trusted `AdapterCapabilities` | `PolicyCandidate` / `Vec<AdmittedStep>` |
| Evidence admission | `AdmissionEngine::admit` / `admission::admit` | Consumed `PolicyCandidate` (or validated `Configuration`), protocol-checked `BTreeMap<String, ProviderEvidence>` | `AdmittedPolicy` / `Vec<AdmittedStep>` |
| Selector projection | `admission::projected_out_steps` | Validated `Configuration`, target name | `Vec<ProjectedOutStep>` |

`AdmissionEngine::preflight` parses the input bytes with `aw_config::Validator`,
computes the lowercase hexadecimal SHA-256 digest of those exact bytes, and runs
`admission::preflight` to validate target existence, event/effect support, tool
selector intersections, transport protocols and failure actions. Semantically
equal documents with different byte encodings keep distinct revisions, matching
`aw-host::Host::revision`.

`AdmissionEngine::admit` consumes the `PolicyCandidate` by value so the
validated `aw_config::Configuration`, revision, target and `AdapterCapabilities`
remain bound to the same snapshot. It checks Provider operations, events,
effects and private-configuration evidence against the preflighted
`PolicyCandidate` requirements without repeating static preflight. Steps using
`aw-hook/v1alpha1` or `native-hook/v1alpha1` require no `ProviderEvidence`
entry. `ProviderEvidence` remains in `aw-provider` as the protocol evidence
carrier (`Description` and `ValidatedConfig`) and is re-exported by
`aw_core::admission`.

`AdmissionError` wraps `aw_config::Error` and carries
`AdmissionError::Rejected` for Core-owned admission rule rejections without
changing `aw_core::Error` used by `Core::prepare` and `Core::execute`.

## Desired requirement projection

`aw_config::requirements::project(&configuration, target)` returns borrowed
`HookRequirement` events and their ordered `StepRequirement` entries. It exposes
the effective event budget, availability requirement, event and step selectors,
Provider reference, effects and separate failure action. The original validated
event and step fields remain accessible for admission checks of guards,
protocols, operations and native steps. Projection requires no entry mode,
Provider evidence, process, socket or installation.

Static admission consumes this projection. Disabled events and steps are omitted;
selector intersections proven disjoint for the configured Adapter are excluded.
Exact foreign native selectors cannot match. Normalized/native alias pairs stay
applicable until the Adapter supplies an actual tool identity. Filtering preserves
step order and does not change the runtime intersection of event and step
selectors. An enabled event with no enabled steps still requires capability
admission, even with `required: false`; an event whose enabled steps are all
projected out is omitted. Event budgets use `execution.default_event_budget_ms`
when no event override is present. Native steps retain their raw semantics and
have no invented Provider effects.

`project` sets `HookRequirement.required` when the event declares
`required: true` or an applicable step declares `assurance: enforce`.
An explicit event requirement applies even if every applicable step uses
`assurance: best_effort`. For a required event, `best_effort_only()` returns
`false` and the descriptor excludes `native_fallback`.

`ShortPolicy::expand` sets the shared event flag only if the event has an
`enforce` step and every target that matches a step also matches an `enforce`
step. If only Pi matches an `enforce` step and OpenClaw matches only an
optional step, the shared flag is `false`. Projection still requires the
event for Pi.

The projection describes desired policy and carries no capability proof. Source
resolution and deployment compilation can consume it alongside the existing
Admission API; runtime registration and execution still use admitted policy.

## Offline deployment descriptors

`aw_core::descriptor::compile(bytes, target, capabilities, availability)` runs
static admission against a trusted existing Adapter profile and produces an
`aw_contracts::deployment::DeploymentDescriptor`. The deployment contract is
registered as `deployment-descriptor-v1alpha1`; its `version` is
`aw-deployment/v1alpha1`. Serialize the returned value with `serde_json`; parse
stored bytes with `DeploymentDescriptor::parse`, which rejects duplicate keys,
unknown fields, invalid shapes and unsupported versions.

The descriptor carries the exact-byte `configuration_sha256`, configured
`target`, profile `adapter`/`version`/`entrypoint`, absolute `endpoint`,
`wait_for_input_submit` and `availability`, plus the contract version.
The compiler emits `observe_session_start: true` for `qoder-public-hooks` when
`session.start` applies to the target. For `claude-resident-hooks`, it emits
`allow_plaintext_http_hosts` when the target grants plaintext HTTP access to
one or more hosts. The descriptor excludes
Provider configuration and execution plans. An `auto` endpoint resolves to
`state_dir/aw.sock`; compilation rejects unresolved or relative service paths.
The compiler reads no environment, starts no process and performs no installation.

An enabled `input.submit` requires input waiting, including an optional event
with an empty step list. Static admission still checks that the supplied profile
supports it. `NativeFallback` conflicts with an enabled required event that can apply to the target.
Compilation, SDK startup, Service registration and policy updates use the same
target projection. An applicable event with no enabled steps still counts. Adapters own profile identities, capability declarations and
stricter service requirements. The CLI derives its profile choices from the
Adapter declarations. Native SDK bindings pass their expected identity and service
requirement to the shared readers, which validate them without framework-name
branches. Core applies the same static admission to every supplied profile.

`descriptor::verify` recompiles the exact configuration bytes, target, capability
profile and availability choice and compares every hint. Use this during
production of trusted deployment artifacts. At startup, SDK consumers must
check the stored configuration digest and expected target/profile identity
before using hints; a digest identifies configuration bytes and does not
authenticate a modified descriptor. Runtime Service admission, Provider checks,
Ready and native adoption remain required.

## Pure Source resolution and Shadow Plan equivalence

`aw_core::resolver` consumes projected `HookRequirement` slices (`spec.events`
remains the single source of truth for desired events, effects, failure actions
and `required` flags) and candidate `aw_contracts::source::SourceCapability`
declarations (`source-capability-v1alpha1`, version
`aw-source-capability/v1alpha1`) to produce a validated
`aw_contracts::hook_plan::ResolvedHookPlan` (`resolved-hook-plan-v1alpha1`,
version `aw-resolved-hook-plan/v1alpha1`) without probing processes, opening
sockets, reading files or invoking `Core::prepare/execute`:

- Candidate Sources that satisfy all requested effects and failure actions for a
  Hook point prefer `SourceKind::Native` first (`Native > Python > Js > Sight`).
- Each controlled Hook point selects at most one `HookAuthority::Control` owner
  (`control_owner`).
- Additional candidate Sources that support `observe` at the Hook point are
  attached as auxiliary `SelectedSource` entries with `dispatches_steps: false`,
  so a policy step is never dispatched more than once.
- Unsatisfied `required: true` requirements fail with
  `ResolveError::UnsatisfiedRequired`; unsatisfied optional requirements are
  recorded as structured `CoverageGap` entries (`Uncovered` or `Degraded`) in
  `ResolvedHookPlan::coverage`.
- When all optional effects on a required event are unavailable, the plan
  retains an eligible dispatch Source and lists skipped steps in
  `unavailable_optional_steps`. An observation-only `Sight` Source cannot
  dispatch configured steps. A native command step requires a `Native` Source
  even with `assurance: best_effort`. Python and JS Sources cannot dispatch it.
- `aw_contracts::source::project_capability_cells` (and
  `python3 src/aw/scripts/check_matrix.py --cells-json`) projects the structured
  `16 × framework` `CapabilityCell` grid across all 16 canonical semantic Hook
  events.
- `resolve_configuration` checks each applicable step against its configured
  Provider protocol before selecting Sources. A boolean Hook (`aw-hook/v1alpha1`,
  including the default) cannot request `replace_input` or `replace_result`.
  Resolved plans allow native command steps on `tool.before` and `tool.after`.
  These steps support `on_error: report` on both events and `on_error: block` on
  `tool.before` when the dispatch owner can block.
- `resolve_shadow_preflight` evaluates `resolve` offline against
  `AdapterCapabilities` and compiles `AdmittedStep` candidates to verify Shadow
  Plan equivalence with `admission::preflight` across all registered framework
  and SDK deployment profiles while leaving the active runtime admission path
  unchanged.

Admission, Source resolution and resolved plan validation share the
`tool.before` input replacement rule. An event can have one enforcing
`replace_input` step, and all enforcing steps must use `on_error: block`.
A first logical rewrite may also observe. A replacement after an earlier
enforcing step, or one that also declares `block`, requires terminal placement
and a dispatch owner with post-permission adoption capability. Admission marks
that step with `post_permission`; route compilation forwards it with the two
tool selectors. Pi checks the original arguments before AW for matching tools.
The Host adds the bound directory to the Provider request as `event.cwd`.

<a id="instrumentation-profiles-contract-only"></a>

## Instrumentation profiles

`aw_contracts::instrumentation::InstrumentationProfile`
(`instrumentation-profile-v1alpha1`, version
`aw-instrumentation-profile/v1alpha1`) is a declarative, side-effect-free
contract describing which Python or JS SDK functions or methods to wrap, which
semantic Hooks they serve, and how Hook fields map from call arguments,
receivers, constants, or return values. Calling
`InstrumentationProfile::source_capability(adapter, entrypoint)` compiles a
validated profile purely into a `python` or `js` `SourceCapability` so the
offline resolver can reason about candidate language-instrumentation Sources:

- Python applications can opt into an executable profile through
  `aw_sdk.profile_source.ProfileSource`. It verifies and wraps Python call sites
  and uses the existing SDK admission and Hook routes. Service, CLI and the
  offline resolver retain their existing responsibilities.
- The optional Node.js SDK ProfileSource probes package identity, installs CJS
  or ESM bindings, and admits its supported Hooks through the existing SDK Scope.
  Service and Provider execution use the same routes as an application-owned
  SDK integration. See the [TypeScript SDK guide](../../../sdk/typescript/README.md).
- A Node deployment may set `requireSessionField: true` on its probe or private
  preload bootstrap. Each target then needs a text `session_id` from a trusted
  application argument or receiver. An active source binds the value at entry
  and checks it at native dispatch. Required availability and a pinned descriptor
  protect the selected entry point. Consumers receive the existing Hook event.
  For `readArtifact(input, sessionId, callId)`, the packaged [deployment example](../../../sdk/typescript/README.md#bind-a-tool-to-its-host-session)
  takes `app-tools#readArtifact` and `arg.1`. It prepares metadata auditing by default
  and compiles a short policy when a consumer is selected.
- **Conservative multi-target merge**: when multiple targets in one profile
  declare the same semantic Hook event, `source_capability` intersects their
  `effects` and `failure_actions` and retains `HookAuthority::Control` only if
  every target for that event is `control`; otherwise the merged event
  downgrades to `HookAuthority::Observe` and drops control effects and control
  failure actions. A Source claims an effect only when every wrapped path for
  that event can enforce it.
- Custom profiles require `code_sha256` on every target. Builtin targets can omit it.
  Supply one lowercase
  64-character SHA-256 digest for the package range, or an object mapping 1–32
  exact package versions to digests. Each key has one to four dot-separated
  numeric segments and at most 128 characters. Every target must match both
  `package.versions` and its own table by exact installed version string.
  An unlisted version fails with `source_probe_package_mismatch`. A different
  method digest fails with `source_probe_fingerprint_mismatch`.
- **Versioned JS package binding**: a JS target's `module` must equal the
  declared `package.name` or a subpath within that package, so the version range
  describes the target's package.
- **Final-result candidate mapping**: a target declaring `security.violation`
  must provide an `output` field binding for the candidate output to be checked.
- **Honest streaming and event boundaries**: AW-produced events
  (`runtime.observed`, `runtime.exited`, `coverage.changed`) are rejected as
  non-instrumentable, and iterator targets (`sync_iter` / `async_iter`) that
  declare `tool.after` `replace_result` or `withhold_result`, or a
  `security.violation` control gate whose `output` reads `result` or a result
  subpath, must declare a bounded `stream` configuration with `buffer: true`.

For an `adapter: sdk` target, `sdk.profiles` selects builtin IDs and
`sdk.profile_files` declares private, digest-pinned files. Configuration
validation checks the declarations and tool ownership without filesystem access.
Offline planning, descriptor compilation and Service preflight load the selected
target's assets. Each file must have custom provenance and a distinct,
non-builtin ID. The combined set must use one runtime and distinct seams.
The descriptor binds the common SDK capability ceiling to each profile ID.
Builtin digests cover canonical JSON. Custom digests cover the original file
bytes. Each SDK verifies that binding before activation, and Service rejects
registration claims above the ceiling.

Managed startup and cooperative setup use the public SDK admission and Scope
protocol. The language adapters support `session.start`, `session.end`,
`input.submit`, `turn.stop`, `tool.before`, and `tool.after`. The production catalogue ships
`mcp.client.python` and `mcp.client.ts`. Only the generic SDK application target
installs these wrappers. The adapter catalog declares the owner of each target's tool boundary and the
client profiles that cover it. Binding selection and offline candidate assembly
read that declaration. Native owners skip the corresponding wrappers and explicit
language candidates before descriptor compilation, launch or resolution.
Admission uses the native entrypoint's actual effects and failure actions, so a
missing native capability remains a coverage gap.

The MCP profiles declare `optional: true` on the JSON input binding. It maps a
Python keyword parameter (also callable positionally) or an own data property of
a Node request object. Omission projects to `{}` for policy checks. Only an input
rewrite materializes the argument.

Both profiles also mark their first-item result text binding as optional. Missing
text produces a null observation. The SDK evaluates the event and step tool
selectors in its Scope to determine whether the current call requires filtering
or withholding. Profiles without an optional result retain their field semantics.
Python rebuilds each container and declared Pydantic v2 field along the replacement path, retaining the native
result type and the original object. Additional instrumentable events remain planned. See [SDK deployment](../../../../../docs/developer-guide/en/aw/deployment/native-sdk.md#builtin-instrumentation-profiles).

## Immutable Scope route compilation

`aw_core::routes` compiles `AdmittedStep` slices and exact `u64` millisecond
event budgets into immutable `PreparedRoutes` snapshots (`compile`) and native
group schedules (`schedule_event`) independently of `Core::prepare/execute`.
Each compiled `EventRoute` retains the whole-event budget, optional final result
replacement step ID, and step failure actions (`on_error`), while `HookRoute`
entries preserve per-step registration order, synthetic `$aw.observe`
observation routes and `SkillCheck` annotations.

The short-policy compiler sets `spec.execution.explicit_hooks`. Route compilation
carries this choice into the snapshot and skips default observation callbacks,
including when projection or admission leaves no steps. At startup an empty
`tool_policy` object means no tool selectors apply. An absent field retains
the existing handling for an unknown startup policy.

Framework dialects in `aw-adapter` supply declarative `RouteOptions` and map
`RouteError` variants into their dialect-specific diagnostics. Standard resident
Source profiles compile through `RouteOptions::standard(capabilities)`; until
the Source SPI takes over callback normalization, `reload::resident_supported`
requires a catalog-registered adapter (`aw_adapter::select`) so unknown
adapters fail early at registration (`registration_adapter_unsupported`) rather
than at callback time (`sdk_adapter`).

`aw-service` caches `Option<Arc<PreparedRoutes>>` on each `Instance` (populated
during `Instance::prepared`, cloned into child task `Scope` instances, and
atomically refreshed by `activate_policy`), so `ScopePolicy` and `sdk_callback`
share one precomputed route snapshot and resolve event and step routes in O(1)
time.

## Invariants and runtime boundaries

`PolicyCandidate` and `AdmittedPolicy` keep all fields private, omit `Deserialize`
and public struct constructors, and expose read-only accessors
(`configuration`, `revision`, `target`, `capabilities`, `providers`,
`requirements` and `steps`). Callers cannot inject unverified `AdmittedStep`
values or swap the configuration or Provider evidence between preflight,
discovery and Host construction. `Debug` formatting omits the parsed
configuration document and Provider evidence so Provider-private values do not
leak into diagnostics.

`AdmittedPolicy` records capability compatibility for the supplied snapshot only:

- `aw-host` remains responsible for bounded `describe` and `validate_config`
  exchanges, runtime file leases, Provider process execution and cleanup.
- `aw-service` remains responsible for active bindings, scopes, step-count and
  call budgets, policy activation gates and durable audit records in
  `aw_core::journal::FileJournal`.
- `aw-adapter` remains responsible for native Hook registration, callback
  verification and actual effect adoption in the target Agent.
