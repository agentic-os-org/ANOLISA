# AW development contract

Read the [repository rules](../../AGENTS.md) first. AW is Linux-only.
Read the applicable references in the task index before editing.

## Product contract

AW is a **neutral policy engine**—a policy executor and semantic Hook runtime
that evaluates and enforces explicitly configured policies uniformly across
heterogeneous Agents and Providers. AW replaces repeated per-framework and
per-component wiring with shared semantic Hook contracts, thin runtime adapters,
independently deployable Providers, and consistent lifecycle management.

**P0 — Preserve native Agent behavior.** When no policy applies, keep AW silent.
Preserve startup, actions, cancellation, output, and exit status. If a policy
permits continuation after an AW failure, preserve the native result or error.
Never replay an action. Limit mandatory enforcement to the affected action or
protected result. Respect native denials and deadlines. Never infer that no
policy applies when the policy state is unknown.

Bound cleanup of AW resources. Background cleanup must not keep the Agent
alive or stop native work. Report unconfirmed cleanup through AW. Test
lifecycle changes against the same Agent without AW, including natural exit.

AW MUST stay strictly neutral:

- Do NOT take over Agent UX, model configuration or routing, native permissions,
  scheduling, business workflows, or vendor-specific product logic.
- Do NOT introduce separate policy engines or framework-specific execution
  systems.

Maintain three first-class integration experiences:

1. AW-managed launch through `aw run`.
2. Application-owned native launch with supported bootstrap or attachment.
3. Application-owned integration through public TypeScript or Python SDKs.

All supported modes MUST reuse shared semantic Hook requirements, capability
admission, instance/task identity, task-stable policy revisions, Provider
execution, audit, and bounded cleanup contracts. Preserve the supported
lifecycle bindings: acknowledged child Scopes for Scope-based entries and
complete request/tool occupancy for admitted native roots (see
[lifecycle bindings](docs/design/en/development/hooks.md#lifecycle-bindings)).
Entry mode determines process ownership and preparation only.

The 16 semantic Hooks share one vocabulary. Select coverage per Hook and
required effect: prefer verified native Hooks, then suitable language
instrumentation or observation Sources. Blocking, modification, and
final-delivery guarantees require verified native adoption. Keep optional
instrumentation out of core SDK imports.

AW owns runtime admission, execution policy, instance/task identity, and Hook
coverage. Distribution owns software installation, upgrades, and composition
(retaining AW's local Provider-extension management boundary). Designated OS
components own resource provisioning and sandbox execution. AW retains bounded
invocation, cancellation, and cleanup for its own resources.

Every new integration or architecture change must deliver a concrete gain in
reusable integration, composable system capabilities, consistent runtime
management, or installable and upgradeable delivery without violating the
neutrality and KISS guardrails below.

## Essential constraints

- Keep framework-specific code out of Service, Core, and Host. Concrete
  Providers belong in `providers/` or independent repositories, outside
  framework crates.
- Keep the Hook path Adapter → Service → Host → executor → Provider, returning
  results to the Adapter for adoption. Keep `Core::prepare/execute` separate.
- Attach requires verified ownership and supported wiring; a PID does not prove
  injection support. App Ready, AW Ready, and actual adoption are separate
  facts.
- Optional panels must stay outside tool admission and execution.
- Preserve denial, cancellation, deadlines, and task policy identity. Reject
  unsupported applicable enabled events, effects, and failure actions regardless
  of `required`; auxiliary observation may degrade only when it carries no
  configured requirement. Never replay tools or uncertain Provider effects.
- Distinguish implemented, experimentally verified, planned, and unavailable
  capabilities explicitly in code, profiles, and docs. Source SPI and Resolved
  Hook Plan remain development targets; current executable support comes from
  code, profiles, and acceptance evidence.

## Layering and KISS guardrails

Every implementation MUST stay restrained and follow KISS: keep primitives
minimal, deterministic, and single-purpose. Reject speculative abstractions,
parallel state machines, and complex runtime workarounds. See the full crate
boundary table in
[Framework and Provider rules](docs/design/en/development/architecture.md).

### Shared public capabilities vs. last-mile adaptation

Framework adapters (`aw-adapter` and optional framework SDK adapter packages)
may bridge last-mile integration, but contributors MUST maintain a strict
boundary and explicit trade-off between shared public capabilities and
last-mile adaptation:

- **Shared public capability layer** (`aw-contracts`, `aw-core`, `aw-service`,
  `aw-host`, `aw-exec`, `aw-provider`, and standalone `providers/*`): carry
  only reusable semantic Hook contracts, admission and identity, policy
  evaluation, audit, and the Provider protocol. MUST NOT absorb
  single-framework shapes, payload-field quirks, or framework-specific
  workarounds into shared crates or general Providers.
- **Last-mile adaptation layer** (`aw-adapter` and optional framework SDK
  adapter packages): keep every adapter thin—limited to capability declarations,
  event mapping, identity and lifecycle verification, and effect adoption at
  stable boundaries. Adding an Agent MUST reuse shared registration, execution,
  Provider, and audit logic.
- **Constrain last-mile complexity**: if a framework needs a private bundle
  patch, disproportionate adapter complexity, or weakening a core invariant,
  mark that effect as unsupported (or declare a narrower assurance mode such as
  `best_effort`) and request a native hook upstream instead of adding an
  adapter workaround.

### Crate discipline

- **Adapter identity stays in `aw-adapter`.** Declare adapter names, profile
  IDs, capability ceilings, and profile-specific hints (such as
  `DeploymentProfile` flags) once in `aw-adapter`. Shared crates
  (`aw-contracts`, `aw-provider`, `aw-exec`, `aw-core`, `aw-host`) MUST NOT
  hardcode adapter or profile string literals; callers pass explicit typed
  options (for example, `CompileOptions`).
- **Prefer profile data over string branching.** In `aw-service` and `aw-cli`,
  read typed declarations from `aw-adapter` instead of adding new
  `if adapter == "..."` checks. Keep unavoidable runtime exceptions narrow,
  documented, and isolated to one place.
- **Enforce one-way crate boundaries.** `aw-adapter` MUST NOT depend on
  `aw-service`, `aw-host`, or `aw-cli`; libraries MUST NOT depend on `aw-cli`;
  framework crates MUST NOT depend on concrete Providers.
- **Extend the owning layer in place.** Prefer one explicit typed field over
  duplicated string matching or mirrored state. Before adding a flag or
  cross-crate contract, confirm which crate owns that fact and extend it there.

## Required reading by task

Read every matching row; linked development rules apply to the same task even
when the edited files are outside `src/aw`. Keep one canonical explanation per
contract and update its index when moving rules.

| Task | Required reference |
| --- | --- |
| Crate boundaries, Providers, packaging or schemas | [Framework and Provider rules](docs/design/en/development/architecture.md) |
| Agent/SDK/Source, Hook effects, attach, readiness or policy updates | [Hook and Source rules](docs/design/en/development/hooks.md) |
| Source code, tests, gates, workflows or releases | [Layout and CI rules](docs/design/en/development/validation.md) · [Contributing](CONTRIBUTING.md) |
| Documentation, support claims or navigation | [Documentation rules](docs/design/en/development/documentation.md) · [Repository standard](../../specs/documentation-standard.md) |

For current support, consult the [capability reference](../../docs/user-guide/en/aw/capabilities.md)
and its linked Agent profiles. For call paths and contracts, use the
[design index](docs/design/en/README.md). Native and release evidence follows
[acceptance guidance](../../contribute/en/aw/testing.md).

## Verification

AW/Provider and AW workflow changes require `python3 src/aw/scripts/check.py`
from the repository root. The CI reference defines scope and native acceptance.
Run documentation link/navigation checks for changed pages. Preserve existing
regression assertions, bound process lifetimes and clean up owned resources.

## Documentation audiences and writing

For AW documentation under `docs/`, `contribute/` and Provider guides, follow
[documentation rules](docs/design/en/development/documentation.md). This anchor
retains the existing contribution-guide entrypoint.
