# AW Hook and Source development rules

[中文版](../../zh/development/hooks.md)

These are required development rules for the tasks indexed in [AGENTS.md](../../../../AGENTS.md). Read the relevant sections before editing.

## Semantics, effects and evidence

Use the existing 16-name vocabulary from the configuration schema:
`session.start`, `input.submit`, `tool.before`, `tool.after`,
`permission.request`, `compact.before`, `compact.after`, `subagent.start`,
`subagent.stop`, `turn.stop`, `session.end`, `model.before_request`,
`runtime.observed`, `runtime.exited`, `security.violation`, `coverage.changed`.
Changes to names, effects or payloads require compatible versioned contracts.
Recognition of a name establishes no executable capability.

Declare support for an event together with its phase, effect, target scope,
entrypoint, runtime profile and adoption guarantee. Keep observed input,
effective execution input, callback result and delivered result distinguishable.
A before check covers the input actually checked; stronger guarantees require
verification of later transformations and the final side-effect boundary.
A result check covers only verified fields and delivery routes, including any
streaming path claimed by the profile. Preserve cancellation and deadlines.
Keep failure actions such as `withhold_result` separate from Provider effects.

Preserve existing `security.violation` final-result check semantics: a supported
gate submits candidate output for a policy decision, including allowed output.
A confirmed finding and a successfully adopted block are separate facts.
Do not redefine the callback as a notification emitted only after a violation.
Likewise, audit lifecycle facts do not establish public Provider Hooks. Native
Session, model Turn, request completion, task drain and process exit require
separate identity and completion evidence. Keep framework-specific event
comparisons in the paired Adapter design references and native tests.

## Lifecycle bindings

Shared lifecycle requirements cover instance/task identity, admission,
task-stable policy revisions, Provider execution, audit and bounded cleanup.
Preserve the existing bindings described in the
[Service registration contract](../runtime/local-service.md) and
[native startup flow](../architecture.md#application-owned-native-startup):

- Ordinary `Register` factories, including SDK factories and QwenPaw, confirm
  root Ready and execute each task through an acknowledged child Scope. Retain
  its route snapshot and policy revision through native cleanup.
- Admitted `RegisterNative` bridges for Qoder, OpenClaw and Hermes execute on
  the native root after Ready. Complete native request/tool occupancy fences
  policy updates through cleanup. Preserve owner authentication and callback
  peer checks; native roots cannot open SDK child Scopes.

Future lifecycle unification requires an explicit mapping of native
request/task identities, admission, update occupancy and cleanup to Scopes,
with migration and regression coverage before changing either binding.

## Source selection and lifecycle

The runtime Source SPI cutover and per-task runtime adoption of a Resolved Hook
Plan remain development targets, while the versioned wire contracts
`aw_contracts::source::SourceCapability` (`source-capability-v1alpha1`) and
`aw_contracts::hook_plan::ResolvedHookPlan` (`resolved-hook-plan-v1alpha1`) and
the side-effect-free solver `aw_core::resolver` are defined and contract-tested
(see [Core admission](../core-admission.md#pure-source-resolution-and-shadow-plan-equivalence)).
The declarative instrumentation contract
`aw_contracts::instrumentation::InstrumentationProfile`
(`instrumentation-profile-v1alpha1`) is likewise contract-tested and compiles to
`SourceCapability` offline. Python and JS applications can activate an optional
ProfileSource through the existing SDK Scope at runtime. An SDK target can
also declare a compiled builtin binding to use the same ProfileSource from
managed startup or cooperative setup
(see [Instrumentation profiles](../core-admission.md#instrumentation-profiles)).
Current Adapters expose prepared capabilities and native wiring; preserve those
executable contracts while introducing the shared abstraction. Do not describe
an unwired runtime SPI, wire field or CLI as active in runtime dispatch.

For new Source resolution, derive requirements per semantic Hook, effect and
guarantee. Prefer native Hooks when they meet those requirements; fill gaps
with verified instrumentation appropriate to the actual runtime. A single
instance may combine Sources. Python implementations may reuse monitoring or
wrapper mechanisms; dowhen is optional. Reuse shared Node/Bun module-patch and
request-gate mechanisms. Keep ptrace/BPF observations within their verified
scope. Runtime interception alone provides no Agent-level semantic association.

Source contracts describe probe, install, verify, activate and teardown, plus
runtime/code identity, phase, field mapping, effect adoption, scope, cost,
failures and cancellation. Public native APIs need declared compatibility and
acceptance evidence; private code patches additionally need target fingerprint
and seam verification. Do not impose private-patch version pins on generic SDK
transport. Keep optional instrumentation dependencies out of core SDK imports.

Assign one dispatch owner for each logical event/phase and admitted policy step,
including observation-only steps. An enforcement boundary has at most one
control owner; auxiliary Sources may add evidence without dispatching the same
step again. Correlate verified generation, Instance, task/request and invocation
identities, including Scope identity where the lifecycle binding uses one;
retain source-local identities and explicit association gaps.
Do not deduplicate by approximate timestamps or tool names. Reuse the Service
ledger and preserve unknown outcomes; never retry uncertain Provider effects
or replay tools to manufacture an exactly-once completion guarantee.

Resolve and verify Sources before admitting protected work. In the planned
model, freeze Source assignments and policy revision for each task. Source
reconfiguration requires re-probe, installation and verification at a safe
boundary; ordinary policy updates do not authorize live patching. Distinguish
App Ready, installed wiring, verified capability, AW Ready and actual adoption.
An attach must not mark earlier in-flight work as protected. At runtime
capability admission (`admission::preflight` and `resolve_shadow_preflight`),
reject unsupported applicable enabled events and unsupported effects or failure
actions of applicable enabled steps, regardless of `required`; an enabled event
with no steps still requires support, and only additional auxiliary observation
Sources carrying no configured requirement may degrade with an explicit report.
In offline multi-source planning (`aw_core::resolver::resolve`), unsatisfied
`required: true` hooks fail with `ResolveError::UnsatisfiedRequired` while
unsatisfied `required: false` hooks are recorded as explicit `CoverageGap`
entries (`Coverage::is_complete() == false`) so runtime admission can reject
any incomplete plan before activation. Explicit native fallback governs Service
availability and cannot relax static capability admission; it must remain
policy-compatible and preserve denial, Provider errors and cancellation.
Source loss follows the admitted failure contract without changing owners
mid-task. Teardown may require restart when the mechanism cannot be removed.

Pure requirement resolution belongs with shared admission; process probing and
installation belong in the Adapter/Source layer. Service owns Instance, Ready,
Scope activation, budgets and audit. Host/executor retain Provider execution.
A Resolved Hook Plan describes integration bindings; keep it separate from the
existing independent `Core::prepare/execute` plan API. Framework-specific code
must not enter Service, Core or Host to add a new Agent.

## Input replacement and native authorization

A `tool.before` plan admits at most one enforcing `replace_input` step. All enforcing
steps on that event must fail closed. A first logical rewrite can also declare
`observe`. Host binds its candidate arguments to the current invocation, and
Service publishes them only after the remaining checks succeed. A rewrite following
any earlier step, including approval, must be last and requires verified
post-permission adoption. The same rule applies if the rewrite also declares `block`.
Both forms preserve the invocation identity, claims and budget. Native denial
stops execution. A Tokenless retry suggestion starts a new invocation.

## Adding an Agent or changing support

New integrations extend existing contracts within the three first-class entry
modes. Do not add a parallel launcher for the same integration mode; reuse its
existing launch, inspection and cleanup flow.

Unified Hooks, managed MCP and policy updates are shared AW capabilities.
Keep configuration, admission, revision handling, lifecycle ownership and audit
in the common framework; Adapters supply native boundaries and effect adoption.
Frameworks may deliver these capabilities in different orders. A missing native
boundary must produce an explicit unsupported capability at admission.

Maintain the paired [capability support reference](../../../../../../docs/user-guide/en/aw/capabilities.md)
in the same PR as any support change. Record the Adapter/Source, supported
runtime profile and entry mode, execution boundary, limitations and runnable
acceptance evidence. Keep design decisions, implementation, contract tests,
native adoption verification and released artifacts distinct. The static grid
covers declared default profiles; conditionally prepared capabilities also need
explicit profile-specific tests and documentation. A successful probe alone
does not broaden default support or prove native adoption.
The README and support reference expose the generated event/effect grid.
The reference adds MCP and update summaries; Agent pages own integration details.

Policy updates must reuse candidate preparation, revision checks, durable audit
and atomic activation. Native request/scope admission and activation must share
a gate; preparation, unacknowledged handoffs and unfinished cleanup count as
occupancy. Retain one policy revision through a task's before/after and MCP
checks. Confirm native route adoption before dispatch, preserve old policy on
rejected updates, and keep uncertain cleanup fail-closed. Describe each Adapter's
verified readiness, launch mode and switching boundary; never infer reload
support from a PID or native settings watcher. Keep external PID attachment,
internal process identity and update target selection distinct. Prewarmed workers
need readiness before their first task. The control plane may pause dispatch for
updates; retain the runtime busy gate and avoid adding active-task switching
without an explicit contract. Post-activation audit failure must stop dispatch
rather than report an unchanged old policy. Document current support in the
capability reference; keep proposed development order in design documents.

Update these together in the same change:

1. Register native dialects and default event/effect profiles in
   `crates/aw-adapter/src/adapter/catalog.rs`; use them when building prepared
   capabilities. Test conditional profile additions and restrictions explicitly.
   Shared Source additions reuse existing dialects where applicable; a new public
   semantic ingress requires an admitted, versioned contract. Keep the
   configuration schema aligned.
2. Implement native normalization, registration, effect adoption and teardown in
   the Adapter/Source layer. Keep launched-child ownership in `aw-exec`,
   application-owned registration and Scopes in Service, and entry-mode
   orchestration in its existing caller. Reuse admission and callback helpers.
3. Add exact runnable case references to `tests/regression-matrix.json` for every
   event/effect and for lifecycle, security and Tokenless composition. Extend
   `crates/aw-cli/tests/regression/native.rs` for new native payloads. The
   shared PreTool and PostTool tests iterate the matrix without a fallback
   dialect, so an unimplemented fixture fails.
4. From `src/aw`, run `python3 scripts/check_matrix.py --write-docs` and
   document native adoption limits in both capability references. Regenerate
   both README grids in the same operation.
5. Add pinned native commands, required reports, an owner and the exact acceptance
   boundary to `tests/native-matrix.json`. Unit suites declare counts; custom
   suites declare JSON result files with exact case names or observed counts.
   Both execution and artifact aggregation verify those reports. Every registered
   Agent must be accounted for; new integrations cannot silently opt out of nightly.
6. From `src/aw`, run `python3 scripts/check.py`. The gate compares the compiled
   catalog with the matrix and schema, resolves case names against real libtest
   executables, rejects missing or ignored cases and checks README and user-guide grids.

Use deterministic service/CLI/Provider fixtures on every relevant push. Keep
real SDK/CLI adoption checks explicit and pinned; describe which native seam
was exercised. A callback transport test does not certify native adoption.
Do not substitute ignored, opt-in or credential-dependent tests for a required
matrix case. Package acceptance separately covers the real Tokenless binary.

## Single-use tool approval

An SDK instance installs a presenter with TypeScript `onApprovalRequested(request, signal)`
or Python `on_approval_requested(request, cancel_event)`. A presenter can answer
`allow_once`, `reject_once`, or `cancelled`, or return the correlated response.
Only a presenter-equipped source can advertise `ask` on its admitted events.
A native prompt emits `permission.request` after its policy checks. A Provider
can interrupt `tool.before` with an `ask` effect. The ten framework adapters
currently advertise zero native approval routes. TypeScript ProfileSource
supports presentation on asynchronous targets.

The Service authenticates the registered owner process. Its `approval_next`
RPC delivers requests for the instance and its child tasks, and returns IDs
of withdrawn requests so the presenter can cancel its UI. The owner submits
`approval_reply`. The execution caller retains the hook and sends
`approval_poll` with the original input text and directory until resolution.
A pending step returns `approval_pending` (the request ID) and `event_id`.
Poll with those IDs, `instance_id`, `raw_input_json` and an explicit `cwd`.
After an initial logical rewrite, the prompt displays the held Provider
replacement while the caller continues checking its original arguments.
A final allow can return the `replace_input` directive with `replacement_json`,
the exact Provider argument text for adoption at a JSON-string boundary.
The Service requires each raw number in the original or rewritten input to
equal its value in the normalized tool arguments. Integer fields preserve
exact signed or unsigned 64-bit values. A floating-point value must represent
the raw decimal exactly. For example, `-0`, `1.0`, `1e2` and `1000.5` can
reach the presenter unchanged. If `1.0000000000000001` rounds to `1.0`,
the Service rejects the call before presenting that snapshot.
The SDKs poll every 40 ms with a two-second RPC limit. A bridge must renew
the three-second caller lease while its native call is live. The Service
enforces the independent monotonic approval expiry.
Closing the hook, losing the caller lease or closing the scope withdraws the
request. The private journal correlates decisions by request ID and digest.

The Service allocates a fresh `requestId` and holds the native call under
its `instanceId`, `sessionId`, admitted `configRevision` and exclusive Unix
millisecond deadline `expiresAtMs`. The request carries the event, `toolCallId`,
tool `name`, and the complete logical native input captured once as JSON text
in `rawInputJson`. A native string includes its JSON quotes. The required `cwd`
holds the effective absolute directory, or explicit `null` for directory-independent
tools. An unknown required directory prevents admission. Include `nativeName`,
structured `requestedPermissions`, machine-readable `reasonCode` and human-readable
`reason` when available. The permission map admits up to 16 categories with
32 distinct strings of up to 512 characters each per category. The complete
canonical AW envelope, including the input snapshot, must fit within 4 MiB.
The response contains only `version`, `requestId` and
`decision`, one of `allow_once`, `reject_once` or `cancelled`.
[Request schema](../../../../crates/aw-contracts/schemas/approval-request-v1alpha1.schema.json) ·
[Response schema](../../../../crates/aw-contracts/schemas/approval-response-v1alpha1.schema.json)

The host presents the complete logical call, directory, permissions and reason
to the authorized user. Hosts MUST display `rawInputJson` verbatim or decode
and render its numbers losslessly. For example, `9007199254740993` and
`1.0000000000000001` must retain their exact values. JavaScript and TypeScript
can render the numeric source tokens from a `JSON.parse` reviver's
`context.source`. Python can retain integers as `int` and decode decimals with
`json.loads(snapshot, parse_float=Decimal)`. Keep the input private. The Service may hash the original
request for audit. Hosts and ACP bridges correlate replies without hashing.

- **Host to ACP client.** Project the session ID, tool call ID, tool name as
  the title, and decoded `rawInput` into `session/request_permission`. The ACP
  tool call's text content carries the effective `cwd` (including null), any
  native name, permissions and reason fields, and the verbatim input snapshot.
  Use this text for approval display: the structured `rawInput` view can round
  decimals. An effective directory also appears in `locations`. Associate the
  RPC with the pending AW request.
  ACP v1 permits automatic selection under client settings. Both manual and
  automatic choices return the same `selected` result. Production hosts MUST
  enable this route only with a trusted client configured to display the full
  snapshot losslessly and require an authorized user to choose manually for
  each request. If the host cannot verify these conditions, it MUST keep the
  route disabled.
  Offer one allow-once and one reject-once option. Map the selected offered ID
  to its decision, or forward cancellation. Reject ambiguous or unoffered IDs.
- **Native ACP Agent to AW.** Retain the Agent's original option IDs. Require
  unique IDs and exactly one option of each single-use kind. Withhold persistent
  choices such as “allow for this session.” Map the AW decision to the original
  single-use ID inside the ACP selected outcome, or return the ACP cancelled
  outcome. Optional ACP `_meta` carries no approval authority.
  [ACP v1 tool permissions](https://agentclientprotocol.com/protocol/v1/tool-calls#requesting-permission)

TypeScript exposes `toAcpPermissionRequest`, `resolveAcpPermissionResponse`
and `SingleUseAcpOptions.fromNative(options).response(decision)`. Python exposes
`to_acp_permission_request`, `resolve_acp_permission_response` and
`SingleUseAcpOptions.from_native(options).response(decision)`. Python's
structured input uses `Decimal` for decimals. Select a decimal-aware encoder
when sending that projection on a JSON transport. Independent owners can run
`presentApprovals` or `present_approvals` against their registered instance.

At resumption the Service authenticates the answering session, checks the
pending request ID and deadline, and consumes the request once. The execution
owner verifies that the held call's logical input and `cwd` still match the
snapshot taken before the wait. A changed or lost call, denial, cancellation or
expiry ends the operation. After `allow_once`, subsequent admitted `tool.before`
steps in the same turn may apply a terminal `replace_input` only on an entrypoint
with verified post-permission adoption. Native permission checks see the original
command and can veto execution. A generic profile can put a pure logical rewrite
first and approval second. The presenter and the native target then receive the
same revised arguments. The Service releases those arguments only after approval.
A presenter includes in-flight request IDs in each poll. The Service reoffers an
unanswered request missing from that list, including after a lost poll reply.
Event-level tool selectors also apply to the native permission prompt.
Audit the decision, native adoption and tool result separately.
[Sandbox resumption requirements](https://github.com/agentic-os-org/ANOLISA/issues/10744)
