# AgentSecCore V2 Policy, SkillSec and daemon

SkillSec supplies scanning, system-key integrity, versions and activation through the Rust
`skillsec` CLI (`skill-ledger` remains a compatibility alias) and a root daemon. See the
[core guide](../../../docs/user-guide/en/agent-sec-core/skillsec-v2.md)
and [migration/acceptance boundaries](../docs/design/SKILL_SEC_PHASE_ONE.md).
Agent Hook migration is separate; the core never calls Python Ledger.

This workspace slice contains the dependency-light contracts, Policy
Administration Point, first-version PAP daemon protocol, Policy-template
validation, protocol-independent Unix-domain-socket service framework, and runnable
foreground process bootstrap, together with a PEP Translator for native JSON
file-deletion rules and Cedar deletion, ordinary-write and file read restrictions, and an
independent Deployment Client. `asc-pcp` provides synchronous attempts and
`asc-policy-runtime/src/reconciliation/` provides the bounded Binding queue,
workers, retry timers and compensation scanning. The daemon stores Policy, Scope
and Binding state in SQLite, including deployment cleanup responsibility.

Each attempt re-reads current state and prepares afresh. Reconciliation writes
update specific fields without carrying spec. Plans and prepared requests are
call-local; a storage failure retains the original write receipt and remote outcome
until its commit is confirmed. See the [runtime design (Chinese)](../docs/design/BINDING_RECONCILER_RUNTIME_DESIGN_zh.md)
for retry, ownership and staged acceptance.

Start the daemon with background Binding delivery:

```sh
sudo agent-sec-daemon serve --socket /run/agent-sec-core/daemon.sock
```

Gateway management is disabled by default. Add `--enable-gateway` to the daemon
command before using credential Policy/Scope or Gateway methods; existing Gateway
state also requires this option. It restores the original synchronous startup
recovery path and saved proxy enablement. The runtime `agent-sec-cli gateway enable`
command still controls activation of a disabled proxy. For systemd configuration,
see the [deployment contract](../docs/design/DAEMON_PROCESS_DEPLOYMENT_CONTRACT_zh.md).

Create the root-owned runtime directory first (0755 for local clients). The daemon entrypoint
starts the reconciliation service. Its `reconciliation.rs`
composition module registers `AgentSightClientFactory::default()` without reading
credentials or contacting the PEP. Each due attempt opens its own Client and reuses
it through preparation and create/update, or through deletion for a saved route.
Only Linux test builds with the `lua-lsm-testing` feature accept
`AGENT_SEC_FILE_BACKEND=lua-lsm`. The packaged daemon rejects that setting at startup.
The default remains AgentSight and saved deployment routes remain stable.
See the [Lua-LSM implementation and validation boundaries](crates/asc-lua-lsm/README.md).
Its production crates separate `asc-policy-translator-lua-lsm`,
`asc-lua-lsm-protocol` and `asc-lua-lsm-client`; the original `asc-lua-lsm` entry
retains compatibility exports and integration tests.
The process-tree AgentSight Client owns its HTTP endpoint and token-file
defaults. Missing or
invalid credentials are retryable Binding failures; each retry reads the token
file again. Network failures also follow the Binding retry contract.
The [Kubernetes container route](#kubernetes-whole-container-file-policies)
connects directly to the enforcer over a private Unix socket.
Individual reconcile panics are caught per attempt; core bookkeeping preserves
completed results and cleanup responsibility, and the worker continues other Bindings.
Storage failures pause target I/O and retry the retained write without consuming the
remote retry budget. Reconciliation startup failure aborts daemon startup. A later
timer or worker scheduling failure leaves the daemon serving queries and
other services, while new Scope assignments are rejected using the unavailable admission error.
Policy writes, queries and Scope deletion remain available.
Individual Binding errors are rescheduled without closing PAP admission; exhausted
CAS contention is distinct from storage unavailability. There is no automatic restart of a failed reconciliation runtime.
Scope responses confirm intent admission, and GET/LIST expose subsequent completion.
Startup restores discovery and pending or interrupted reconciliation from SQLite.
A same-boot daemon restart preserves Ready Bindings, their deployment receipts
and terminal failures. Interrupted apply/delete operations follow the existing retry budget.

The Rust `agent-sec-cli` exposes nine Policy, Scope and Binding administration commands through
an explicit daemon socket. Its Cargo package and source directory remain `asc-cli`;
the executable target is `agent-sec-cli`. See the [CLI reference](../../../docs/user-guide/en/agent-sec-core/policy-cli.md)
and [lifecycle acceptance criteria](../docs/design/POLICY_SCOPE_BINDING_CONTRACT_zh.md#6-可执行验收).

`agent-sec-cli inject-credential --builtin github` adds an unreleased root-only
shortcut for publishing a credential Policy for the selected Agent type and owner UID. See the
[credential injection reference](../../../docs/user-guide/en/agent-sec-core/policy-cli.md#built-in-credential-injection-unreleased-v2).

The Rust CLI also provides local sandbox execution:

```bash
agent-sec-cli sandbox run --permissions permissions.json -- command
```

`asc-pep-runtime::prepare_launch` resolves the command, and `execute` installs the
caller-supplied `OsPermissionSet` through the sibling static `linux-sandbox`
helper. This path does not connect to the daemon. See the
[sandbox guide](../../../docs/user-guide/en/agent-sec-core/sandbox.md) for the
permission format and the [execution design](../docs/design/LINUX_SANDBOX_PEP_DESIGN_zh.md)
for preparation, installation and process-lifetime boundaries.

`asc-pep-runtime::PepRuntime` adds authorization for embedding applications through
`DaemonAuthorizationClient`. The daemon reads PAP's current effective Cedar policy set,
returns ALLOW/DENY/MODIFY/STEP_UP/DEFER, and records owner-bound execution receipts
through `authorization.evaluate` and `authorization.report`. Approval remains in
the application, and execution uses the same local backend. PAP includes Cedar sources
whose statements all have explicit principal headers; Cedar matches the request against
the combined set independently of Scope/Binding assignments. Authorization is always
enabled; an empty set denies requests. There is no separate authorization configuration
or environment-permission ceiling. A decision must be accepted within 60 seconds.
Remove the old `--authorization-config` argument when upgrading and express shared
restrictions in PAP-managed Cedar. Review the old baseline/task intersection semantics
before adapting request policies to the combined set; see the
[sandbox guide](../../../docs/user-guide/en/agent-sec-core/sandbox.md) for migration.

The current crates are:

- `asc-foundation-types`: bounded transport-independent identifiers and revisions.
- `asc-policy-types`: authored Policy and immutable prepared Policy/Scope/Binding
  snapshots, template validation, and target Adapter contracts. Snapshots retain
  `policyId`, `policyName`, `revision` and `template`.
- `asc-os-permission-types`: the versioned OS permission set.
- `asc-sandbox-types`: local invocation, path identities, mount plan and backend results.
- Runtime requests, decisions and receipts live in `asc-daemon-protocol::authorization`.
  `AuthorizationRequest<C>` carries principal/action/resource entity references and
  a consumer-specific context. `OsAuthorizationRequest` binds the OS context to
  `process.spawn`; the current daemon evaluates only this specialization.
- `asc-pep-runtime`: command and path preparation, strict sandbox execution and
  installation-handshake supervision, plus upper-PEP authorization, approval and
  receipt handling for embedding applications.
- `asc-landlock`: apply static Cedar file policies before a Linux command starts.
  The standalone CLI can probe the kernel and rehearse policy installation.
  See the [standalone Landlock user guide](../../../docs/user-guide/en/agent-sec-core/landlock.md)
  for commands, report fields and execution policy behavior.
- `asc-pdp-runtime`: OS request evaluation over a combined Cedar policy set, advice
  handling and five-state decisions within the requested permissions.
  PAP supplies revision-pinned Sandbox statement selections to the daemon.
- `asc-policy-cedar`: library-only Cedar frontend with a pinned file/process and
  whole-network permission schema, strict SDK validation, common-subset checks
  through `validate` and official typed PST output through `pst`. Agent Hook
  actions can add separate typed contexts.
  CLI, PAP, Intent and the runtime share `seccore.system` revision 3. Bare file rules
  can be pinned to manual Scopes. Exact agent predicates select automatic process
  assignments and explicit subjects can authorize Sandbox requests.
  The AgentSight adapter translates and deploys supported deletion, write and file read rules. See the
  [frontend contract and tests](../docs/design/POLICY_FRONTEND_AST_AND_TRANSLATION.md#86-cedar-frontend-library).
- `asc-policy-translator-agentsight`: translates immutable Binding snapshots into
  target plans. Native JSON supports block + file/write + operation=delete without
  history and produces DSL for processes or structured JSON for Kubernetes
  containers. Cedar supports a bounded `forbid` subset for deletion
  and ordinary writes plus exact-file and directory-tree read denial, producing structured file-protection JSON. Unsupported
  rules reject the entire translation. Backend validation occurs at deployment.
- `asc-agentsight-client`: deploys process trees through the server HTTP API
  and verified Kubernetes containers through the enforcer cgroup API. Each
  route checks the applicable capabilities and owns its cleanup references.
- `asc-policy-target-contracts`: shared, PEP-neutral `TargetBindingAdapter` and
  `TargetDeploymentClientFactory` and `TargetDeploymentClient` ports; data lives in `asc-policy-types::target`.
- `asc-policy-repository`: shared Binding aggregate data, consistent reads and
  field-scoped conditional writes; independent of reconciliation implementation.
- `asc-pcp`: synchronous single-attempt `BindingReconciler::reconcile` core over
  repository, Adapter and Client ports, with fresh preparation on every attempt.
- `asc-policy-runtime`: bounded Binding queue, workers, retry timers, compensation
  scans and owned shutdown; the daemon supplies target-specific composition.
- `asc-pap`: transport-independent revisioned Policies, immutable Scope assignments and
  system-owned Binding admission over the repository port. PAP validates authored
  templates before saving them.
- `asc-policy-repository-sqlite`: authoritative Policy, Scope and Binding storage,
  atomic lifecycle writes, status CAS, durable write receipts and recovery scans.
  Tests use its `test-support` feature for isolated temporary on-disk databases.
- `asc-daemon-protocol`: strict request/response contracts and an explicit
  allowlist for nine Policy, Scope, and Binding administration methods.
- `asc-daemon-handler`: inbound protocol adapter that decodes daemon requests,
  applies server-owned authorization, routes PAP methods, and projects protocol
  responses through the application port.
- `asc-daemon-core`: trusted Principal construction boundary and the
  `PolicyAdministration` application port. `PapService<R>` implements this
  port directly, so repository generics do not leak into dispatch.
- `asc-daemon-service`: bounded UDS admission, one-request framing, kernel peer
  credentials, dispatcher/rejection-encoder injection, connection isolation,
  dispatch cancellation, and controlled drain.
- `asc-daemon-client`: synchronous UDS client preserving complete responses, with
  a single connect/write/read deadline and no retries or local fallback. It uses
  standard-library blocking I/O and `socket2` for bounded connect; neither it nor
  the CLI binary requires a Tokio runtime.
- `asc-cli`: command parsing, typed Policy request construction and Policy output;
  server dependencies are test-only. `commands.rs` registers and dispatches the
  top-level commands; `commands/{policy,scope,binding}.rs` own their arguments and
  request mappings, with pagination and encoding helpers in `commands/common.rs`.
  `capabilities.rs` adds the V1-compatible environment-variable capability view,
  which is rendered locally without a daemon endpoint; its migration contract and
  the remaining gaps are recorded in
  [`V2_CAPABILITY_VIEW_MIGRATION_zh.md`](../docs/design/V2_CAPABILITY_VIEW_MIGRATION_zh.md).
- `asc-daemon`: foreground process and composition root that configures and
  injects concrete adapters into the daemon service.
- `asc-model-client`: shared loopback client for local inference (Ollama),
  plus an explicitly configured HTTPS OpenAI-compatible provider for Intent.
- `asc-intent`: task/command-to-Cedar generation against the unified schema with official
  parsing, canonical absolute-path checks and Strict validation. It does not
  approve, persist, deploy or enforce candidates.
- `asc-capability-prompt-scan`: prompt injection/jailbreak scanner combining
  a rule engine, model-backed classification and multi-turn intent detection;
  served by the daemon through `action.prompt_scan`. It supports `fast`,
  `standard`, and `strict` single-turn text scans, plus `multi_turn` with the
  conversation triple in `history`/`text`/`assistantResponse`; an optional
  `model` field overrides the L2 backend.

PAP semantics and executable acceptance criteria are defined in the
[lifecycle contract](../docs/design/POLICY_SCOPE_BINDING_CONTRACT_zh.md).
Storage, recovery and rollback boundaries are defined in the
[SQLite design](../docs/design/POLICY_SQLITE_PERSISTENCE_DESIGN_zh.md).

The [scan capability development guide (Chinese)](../docs/design/V2_SCAN_CAPABILITY_DEVELOPMENT_GUIDE_zh.md)
maps Prompt Scan and Code Scan migration work onto the repository architecture, including module
locations, dependency order, interface boundaries, and acceptance requirements.
The workspace now exposes `action.code_scan`, `action.pii_scan` and `action.prompt_scan`
through the common Action Runtime. PII migration and its future policy boundary are described in the
[two-stage PII design](../docs/design/PII_V2_MIGRATION.md).

## Guided authoring and verification

`intent init --interactive` and `intent init --requirements` compile reviewed requirements locally.
`intent propose --interactive` uses `intent.extract` once for untrusted suggestions. Local review
and `intent verify` share the finite interpreter. The optional `--active` view uses the administrator-only
`intent.authorization_snapshot` method. Only `--symcc` starts a local solver.
See [the guided CLI reference](../../../docs/user-guide/en/agent-sec-core/policy-cli.md#guided-intent-and-verification-unreleased-v2).

## Intent candidates

`agent-sec-cli intent propose` sends only the task text to the configured model,
which directly returns Cedar against the unified schema. The response
is exactly `{"policy":"...","unresolved":[]}`. The unconfirmed draft preserves
that response and task provenance; it does not grant authorization.

The task proposal has no path inputs: its request carries only the task text and a TTL.
The daemon builds the candidate without reading host files, inspecting path metadata or resolving symlinks. The model resolves absolute paths from the
task itself and reports ambiguous targets in `unresolved`. The artifact preserves the validated draft. A command-mode sandbox hook supplies its
runtime permissions through its deployment preset. The prompt groups explicit write grants and restrictions by requirement.

Enable `ASC_INTENT_ENABLED=true` and supply `DASHSCOPE_API_KEY` in the daemon startup
environment. Cloud calls may incur charges. `deepseek-v4.1-flash` remains the default;
`ASC_INTENT_MODEL` and `ASC_INTENT_BASE_URL` can select another model and
OpenAI-compatible HTTPS service. Use `ASC_INTENT_THINKING=provider` if that service
does not support the DashScope thinking extension. There is no automatic model
selection or local fallback.

Rust parses the original Cedar with the official parser, checks inspectable absolute
path expressions, rejects unbound templates, model-supplied Subject/File identities
and unsupported annotations, then runs official Strict validation against
`asc-policy-cedar/schema/seccore.cedarschema`. It does not rewrite
model semantics or prove task completeness. Compatibility findings preserve the validated draft. OS network approval occurs at command launch; individual connections cannot be gated by that approval. The prompt requires unresolved identities,
necessary conditions, approvals and obligations to be reported rather than silently
removed. `unresolved` is model-reported, not a complete gap or conflict detector.

Requests use `asc.intent.request.v1`, drafts `asc.intent.draft.v1` with
`cedar-policy@1`, and candidates `asc.intent.candidate.v1`. Candidates contain the
original `draft`, final `artifact`, TTL, hashes and `notes`, including a per-statement review
derived from the validated Cedar. The Cedar export includes
coverage by requirement and review notes for confirmation gates and compatibility findings.
CLI rechecks provenance, versions, TTL and hashes, and rebuilds the expected artifact
from `draft.policy` with its embedded schema. Upgrade CLI and daemon together;
version mismatches fail instead of adapting.

`--format` accepts text, JSON or Cedar. Every outcome is single-shot: a candidate,
including one with nonempty `unresolved`, is displayed and exits 0, and no format
prompts for input or requests approval. Only an unexpressible task, a transport
failure or a validation error changes the exit status. Empty `unresolved`, Strict
validation and hashes do not establish correct understanding, process binding or
enforcement. TTL, trusted approval, Scope/Binding selection and execution remain
downstream; this path does not connect to PAP.
See [the Intent reference](../../../docs/user-guide/en/agent-sec-core/policy-cli.md#intent-propose-a-candidate-from-a-task)
for configuration, constraints and output semantics.

### Command Cedar API

For hook integrations, `intent.propose_command` accepts existing command/cwd values
and returns unapproved Cedar, without requiring a base policy or changing the hook.
This is a V2 API addition in the source tree, not an integrated sandbox workflow.

```json
{"method":"intent.propose_command","params":{"format_version":"asc.intent.command.request.v1","command":"read -r line < report.csv","cwd":"/work"}}
```

The result is `{"outcome":"candidate","policy":"Cedar text"}` or
`{"outcome":"needs_clarification","reasons":["missing information"]}`. Any
model-reported ambiguity discards the partial policy. Empty Cedar requests no permissions.
The API validates Cedar syntax, paths and types, but cannot prove that the model
identified every required operation or chose minimal permissions. The API itself emits no
`requested_permissions`, reads or rewrites no base policy, and calculates no effective
permissions. It publishes no policy and executes no command either, so PDP mapping, approval
and hook/sandbox integration remain separate work.

The Rust entry point is `asc_intent::propose_command` with `CommandInput { command, cwd }`.
The RPC uses the existing Intent model configuration and requires authenticated
`LocalUser` access. Requests from the same UID can run concurrently, subject to
daemon connection limits and a 35-second dispatch budget. The command and working
directory are sent to the configured model service and can contain sensitive data
or incur charges.
`agent-sec-cli intent propose-command --command <text> [--cwd <dir>]` wraps the RPC for
hook callers, defaults to JSON output and keeps `--format text|cedar`; `--format text`
groups permissions as read/write/exec/spawn/network and falls back to the exact Cedar
when a condition cannot be summarized. `--format cedar` prints the unapproved candidate with
its caveats as comments, and that text is the artifact a later approval step consumes. The
candidate covers only the command's own demand, so the program, cwd and loader paths are still
not included; the CLI adds none of them.
The PDP restricts every request to the PAP-managed Cedar policy set.
A candidate returns determinable permissions plus `caveats` for gaps such as an
unresolved PATH lookup or unknown script behavior. When a required file target depends
on shell parameter expansion, the result asks for a literal path. A command with no
file, process or network action can return an empty candidate and keeps its caveats.
There is no TTL.
See the
[command contract (Chinese)](../docs/design/DAEMON_PROTOCOL_V1_zh.md#191-target-v2已实现-单次命令-cedar-api)
for field budgets and errors, plus the offline `command_api_*` daemon and `command_*`
CLI tests.

### Intent source layout

`asc-intent/src/` contains five Rust files:

- `lib.rs`: public entry points and module declarations.
- `intent_extraction.rs`: task or command/cwd model input, command prompt, response parsing and task drafts.
- `policy_validation.rs`: native Cedar/path checks, escaping and Strict validation.
- `policy_summary.rs`: read/write/exec/spawn/network summary for `--format text`; presentation only, never an authorization result.
- `policy_generator.rs`: command outcomes and task candidate orchestration, TTL, hashes and safety notes.

The generation instructions in `asc-intent/prompts/policy-generation.md` are
embedded at build time. Entity, action and field semantics come from the embedded
schema and its comments; the prompt keeps generation constraints instead of
duplicating those definitions.

### Extending schema support

Intent embeds `asc-policy-cedar/schema/seccore.cedarschema` into both model input
and Strict validation; it does not generate or expand the schema. Compatible type
or field additions that leave identity, path and protection contracts unchanged
normally need only a schema update and rebuild in Intent, plus targeted tests.
Identity or path changes still need aligned frontend checks; new modification
actions need explicit hard-protection semantics. Request producers and enforcement
must implement new capabilities separately; schema typing does not provide them.
Incompatible protocol semantics need explicit version changes, and CLI/daemon
must use matching schemas.

Tests in `asc-intent/tests/policy.rs` use official Cedar authorization to check
paths, program/argument/attribute conditions, operation-specific complements,
composition and immutable protection. Strict typing is not a substitute for
producer invariants such as complete argument indices, normalized paths or rename
endpoints. No task-to-policy semantic equivalence checker is implemented.

From this workspace on Linux, run `cargo test --locked -p asc-intent` to
exercise task generation with scripted model responses. To exercise the same
proposal API with DashScope, export `DASHSCOPE_API_KEY` and run:

```bash
cargo test --locked -p asc-intent --test policy_prompt \
  dashscope_exact_file_protection_fixture -- --ignored --exact --nocapture
```

This opt-in test prints the candidate or clarification as JSON. Set
`ASC_INTENT_TEST_TASK` to test your own task text. The test sends that text to
DashScope and can incur charges for generation and repair. Both test commands
run directly against the Rust library without starting a daemon.

Current-version candidates can be checked offline through the ignored
`real_model_candidate_case` using `ASC_INTENT_CANDIDATE`, `ASC_INTENT_WORKSPACE`
and optional `ASC_INTENT_CASE` (`deny-etc`, `unsupported-network`). Without a case,
this validates structure and Strict, not task semantics. Historical real-model
archives keep their original versions and cannot be relabeled as new verification.

## PII scanning

`asc-capability-pii-scan` provides a transport-free Rust detector, immutable centralized
rule sets, a typed report, executor and safe audit projector. The daemon loads built-ins
and the optional `/etc/agent-sec/pii-checker/rules.yaml` once; `--pii-rules` accepts an
administrator-selected absolute path. Restart applies rule changes. There is no HOME
lookup or caller-selected file access.

`agent-sec-cli --socket /run/agent-sec-core/daemon.sock scan-pii --stdin --redact-output`
reads input locally and invokes `action.pii_scan` using LocalUser authorization.
The response preserves V1 fields with coverage, input digests and rule identity under
`summary`; `deny` classifies findings and is not a PDP decision. Authorized parameter
failures use the same Finalizer as normal scans. V1-compatible opaque trace metadata
is accepted through the shared CLI `--trace-context` adapter and top-level OTel
carrier/compatibility envelope; PII params reject `traceContext`. Finalizer reads
correlation from Context, while kernel peer identity is passed as `CallerIdentity`.
Opaque labels are not OpenTelemetry IDs. Business requests retain 4 MiB capacity
with a separate 32 KiB propagation allowance; responses remain limited to 4 MiB.

See the [PII user guide](../../../docs/user-guide/en/agent-sec-core/pii-checker.md)
for limits, rule migration, compatibility differences and rollback. Hook/RPM tests
exercise real Rust subprocesses without switching Agent hosts.

## Daemon service boundary

`asc-daemon-service` is a `PARTIAL_MIGRATION` work package. It preserves the V1
one-request-per-connection LF/EOF framing, bounded first-frame read, bounded
connection admission, and socket ownership cleanup. Normal response encoding
belongs to an injected dispatcher; transport rejection encoding belongs to a
separate protocol-only port. Its acceptance type is current-version contract
testing with socket bytes and fake handlers. The V1 Python daemon is discovery
evidence only and is not linked or executed by the Rust runtime.

The service framework does not deserialize a daemon request, generate protocol
request IDs, choose authorization roles, or render protocol errors. The concrete
`asc-daemon-handler::DaemonDispatcher` receives a bounded raw request frame and
owns method routing. Method
allowlist routing is internal to that one dispatcher implementation; it is not a
second service dispatch layer. A separate `RejectionEncoder` receives typed
transport failures and must remain independent of PAP/Repository state.

The PAP request path is:

```text
UDS frame -> DaemonDispatcher -> method metadata authorization
          -> PapHandler -> PolicyAdministration -> PapService<R, C>
```

RPC reuses the domain `PolicySource`, `ScopeSelector`, `PreparedPolicy`,
`PreparedScope`, and `BindingView` types. It does not define result wrappers for
each CRUD operation. `PolicyAdministration` intentionally mirrors the use cases
once: it erases `R`/`C` before dispatch and repeats authorization at the
application boundary; there is no additional `PapServiceAdapter` forwarding
object.

Policy create/update accepts native JSON templates and Cedar source envelopes.
PAP validates Cedar against its exact schema before saving source; the shared
source decoder reads historical native Policy, Scope and Binding snapshots.
Native serialization is unchanged. SQLite schema version 6 stores session IDs
and the deployment shared by each group of cgroup Bindings. Saved Cedar
source can be passed to the existing `asc-policy-cedar::pst` entrypoint to
regenerate the official PST under its saved schema. The PEP Translator supports
Cedar `forbid` deletion, ordinary-write and file read restrictions. Unsupported semantics reject
the entire translation. The Deployment Client checks capabilities and applies the plan.

The current bootstrap bounds frame read, application dispatch, rejection
encoding, response write, connection drain, and final Tokio runtime shutdown.
Dispatch timeout releases transport capacity and signals cooperative cancellation;
it cannot forcibly stop an application blocking call that ignores that signal.
The framework also cannot prove that a concrete PAP/Repository avoids global
locks; that remains a required direct-consumer concurrency test at integration.

The current `asc-daemon` executable composes and registers the PAP dispatcher and
protocol rejection encoder from `asc-daemon-handler`. It composes `PapService`
with a root-managed Principal policy and the SQLite Repository. New Policy databases use
`/var/lib/agent-sec/policy/policy-state.db`. The system unit provisions the
Policy and SkillSec state directories with mode 0700. The daemon checks both
database locations and continues to use a sole, safe legacy database at
`/var/log/agent-sec/policy-state.db`. Unsafe legacy state or databases at
both paths block startup. A nonempty `AGENT_SEC_DATA_DIR` selects only
`$AGENT_SEC_DATA_DIR/policy-state.db`. After validating ancestors, the daemon
repairs the selected directory's permissions to 0700 if it owns the directory.
The data directory must be private (0700), with
database and lock files restricted to 0600. Unrepairable permissions, incompatible
schema and corruption fail startup; the daemon never deletes or rebuilds this state.
An independent database lease prevents two socket namespaces from sharing it.
See [persistence, upgrade and recovery](../docs/design/POLICY_SQLITE_PERSISTENCE_DESIGN_zh.md).
The daemon and CLI default socket is `/run/agent-sec-core/daemon.sock`;
a nonempty `AGENT_SEC_DAEMON_SOCKET` overrides it, and explicit `--socket` takes
precedence over both. Both entrypoints require absolute paths. HOME and
XDG_RUNTIME_DIR do not select a daemon namespace. The V2 RPM stages a system
unit running as `root:root`, with a 0755 runtime directory and 0666
socket. Ordinary users can connect; server-side peer-UID authorization still
protects policy administration. Runtime directory validation, a retained flock and conservative stale
socket recovery protect this namespace. Storage recovery has independent acceptance
in the [SQLite design](../docs/design/POLICY_SQLITE_PERSISTENCE_DESIGN_zh.md).
See [systemd acceptance](../tests/v2/systemd/README.md) for deployment,
validation and upgrade boundaries.

UID 0 is always a Policy administrator. A deployment operator can add other UIDs
at startup with repeatable `--policy-admin-uid <UID>` options. Omitted means root
only. Configured administrators cannot delegate other UIDs at runtime; that API
still requires root. The allowlist is process-local and must be supplied on each
startup. Configuration-file loading, persistence and management RPCs remain later
work. Authorization does not change OS socket permissions or deployment topology.

Code scanning is available to any caller that can connect to the UDS. Its
`LocalUser` access policy imposes no administrator or UID allowlist check;
kernel peer credentials supply audit attribution. PAP methods still require root
or an explicitly configured administrator. Audit storage remains private
(`0700` directory, `0600` files).

Run the daemon in the foreground (the existing directory must belong to the
process UID, have mode 0700, 0750 or 0755, and have protected, non-symlink ancestors):

```bash
cargo run -p asc-daemon -- serve --socket /absolute/existing-directory/daemon.sock
```

`asc-daemon-handler::DaemonDispatcher` implements `RequestDispatcher` directly
and is injected by the executable composition root together with
`JsonRejectionEncoder`. PAP is one
registered method family inside the dispatcher; the service framework and
rejection path remain independent of PAP and its repository.

## PAP RPC contract

The daemon exposes five Policy operations (create, update, get, list and delete)
and two queries (get and list) each for Scopes and Bindings. Scope and Binding
write methods return `unknown_method`. Success uses `{requestId,result}` and
failure uses `{requestId,error}`.

Exact inputs/results are frozen in `asc-daemon-protocol/tests/fixtures/pap-methods.json`.
The stateful `pap-crud-e2e.json` fixture covers Policy creation, updates, queries and deletion. Rust CLI/UDS/bootstrap tests and
`tests/v2/e2e/test_policy_cli_e2e.py` exercise the public surface. Real procfs to
PAP/runtime/Adapter component tests use a scripted Client.
`tests/v2/e2e/test_policy_delivery_e2e.py` additionally runs real CLI and daemon
processes through SQLite, discovery, the Adapter and the production Client to an
HTTP mock at `127.0.0.1:7396`. It reuses the Binding/template and AgentSight wire
fixtures, checks automatic deployment of the published revision,
then verifies remote deletion and local Scope/Binding cleanup. Run it in the root
E2E environment with that port available; an existing token file is preserved,
and only a token created by the test is removed. The existing
`make test-e2e-rpm-v2` target collects it. These checks do not prove live kernel
enforcement.

Policy and complete Scope admission reject encoded records larger than 1 MiB
before mutation. List pages stop at a 3 MiB item budget, leaving room in the default
4 MiB response frame. Advance offset by `items.len()`, not by the requested limit.
`total` is the count before pagination. Large templates can therefore pass CLI file
validation but fail daemon admission.

## Policy revisions and immutable Scope assignments

The [lifecycle contract](../docs/design/POLICY_SCOPE_BINDING_CONTRACT_zh.md) is implemented
with SQLite storage. Policies retain a stable ID and only their current
complete record. Changed content advances a never-reused revision; identical content
is idempotent. Deletion retains the allocation head. Old revisions are not queryable.

The daemon derives Scopes from deployable Cedar statements using process or cgroup selectors. Each Scope stores the admitted Policy snapshots. Source Policy updates
and withdrawals drive reconciliation.

Discovery submits complete
known instance sets to PAP, which deduplicates and writes real Binding intents.
Unreadable processes remain selected; only confirmed exit or mismatch retires them.
Each Binding contains one Policy snapshot, its Scope and its concrete subject.
Process Bindings pin the boot ID, PID namespace, PID and start time through retries.

### Cgroup file policies

Use the ordinary Policy API or CLI with `seccore.system` revision 3.
Only `file.read` and `file.write` accept an explicit `principal is SecCore::Cgroup` header. Each statement selects one target through positive
equalities in `when`. The selector leaves the file policy body unchanged.
The daemon derives a Scope and discovers instances asynchronously. Check the
Binding for the intended revision and instance. Saving a Policy alone does
not establish enforcement. See the [CLI examples](../../../docs/user-guide/en/agent-sec-core/policy-cli.md#cedar-policy-source).

**Session plans are limited to SecCore.** In `when`, join the host cgroup or
Kubernetes container selector with `principal has sessionId && principal.sessionId == "A"`
using `&&`. IDs are case-sensitive and limited to 256 UTF-8 bytes.
Blank IDs, control characters, patterns
and negated session conditions are rejected. Omitting the session condition
selects the whole cgroup.
The [example policies](fixtures/reconciliation/session/) share one Scope and
one discovery worker. For a verified instance, P0 supplies the baseline, P1
has separate Bindings for A and B, and P2 adds an independent Binding for A.
These four Bindings produce three plans. Removing A's statements from P1
rebuilds A's plan from P2 alone and leaves the other two plans intact. The application
must withdraw the relevant statements or policies when a session ends.

Session deployment requires the [single-Runtime deny protocol](https://github.com/Daydreamer-Li/anolisa/blob/fbab8da2a91924960e34184bb71f70869271f83c/src/agentsight/docs/design/session-file-guard-integration_zh.md),
an observed Kubernetes memory-v1 cgroup and a Runtime registered by the platform.
AW must mark execution with the same Session key. Host and directory targets
remain unsupported for sessions. Check the Binding receipt before relying on
ordinary file syscall coverage. The socket tests do not verify live enforcement.

Removing the last Session source clears its denies with a versioned Apply.
Recreating the policy uses the same authorization and the recorded version.
SecCore does not initialize sessions without policies. On this candidate,
managed paths deny access until the first successful Apply. Even an empty
Session policy can prevent detaching the container baseline.

On a standalone host, use `principal has cgroupId && principal.cgroupId == "5690"`.
Use the live non-root cgroup's canonical decimal ID as a string. Discovery
requires the full memory v1 hierarchy at `/sys/fs/cgroup/memory` or a unified
v2 hierarchy at `/sys/fs/cgroup`. The worker walks directories from the
hierarchy root, verifies the kernel ID and depth and pins the boot and
hierarchy. A complete scan finding no such object or a changed identity retires
the selector. Remove the stale assignment before targeting a new object.
The Host registration sends only boot ID, hierarchy, cgroup ID and root level.
Sight b3175f5 accepts this wire shape but lacks a standalone Host provider.
Host discovery and registration tests do not demonstrate Host enforcement.

### Kubernetes whole-container file policies

```cedar
forbid(principal is SecCore::Cgroup,
       action == SecCore::Action::"file.read", resource is SecCore::File)
when { principal has kubernetes && principal.kubernetes.containerName == "agent"
       && resource.path == "/workspace/secret" };
```

Inject `POD_UID`, `POD_NAME` and `POD_NAMESPACE` from the Downward API in
osharness. Set `AGENT_CONTAINER_NAME` to the regular business container.
`OSHARNESS_CONTAINER_NAME` defaults to `osharness`. A selector may also require
`principal.kubernetes has podUid && principal.kubernetes.podUid == "<pod-uuid>"`.
Both the name and any supplied UID must agree with deployment configuration.
Keep the service account token and CA in the standard projection in osharness.
Its Role needs `get` and `watch` on `pods` with `resourceNames` limited to
the actual Pod name. The containers can use separate PID namespaces.

Submit built-in and dynamic policies through `policy.templates.create` and
use normal updates and deletions. The daemon no longer imports an image policy
at startup. Reissue old bootstrap policies with an explicit principal before
switching deployments. Keep the database private to this deployment.
Without an explicit Pod UID predicate, a new configured Pod UID selects a new
Scope. Multiple Policies for one container share discovery and keep independent
Bindings. SecCore builds one complete file plan per verified cgroup instance
and optional session. Each policy contributes only its selected file rules.
Targets with the same path, kind and exclusions combine their protection bits.
Conflicting definitions or more than 64 distinct targets fail the group
before Apply. A failed Session installation may leave the authorization
blocked. The baseline keeps its previous installation until replacement
or withdrawal. An unrelated baseline installation on the registration
still causes `AGENTSIGHT_CGROUP_BINDING_CONFLICT`.

The deployment keeps its own ID and revision across source changes and daemon
restarts. On upgrade SecCore reuses a single known installation and checks
unconfirmed sibling references before replacement. Reconciliation serializes
work per group and checks its membership again when saving results.

The default Kubernetes discovery path (`AGENT_SEC_POD_CGROUP_DIR` unset)
requires the snapshot helper at runtime. For Linux x86-64 `osharness` images,
build it from the repository root in the image builder.

```sh
make -C src/agent-sec-core stage-kubernetes-cgroup-probe BUILD_DIR=/out
```

The builder needs a C compiler, Clang with the BPF target, libbpf development
files, pkg-config and `src/agentsight/src/bpf/vmlinux_x86.h`. Copy the contents
of `/out/v2/cgroup-probe/rootfs/` into the runtime image at `/` and include
the matching libbpf shared library. The daemon starts the helper on demand.
The default host build, RPM and raw packages omit the probe. Kubernetes
deployments using the read-only cgroup v2 directory can also skip this step.

Discovery with the probe requires kernel BTF, raw tracepoints and mmap-able
BPF array maps. A separate legacy memory controller selects `v1_memory`.
Otherwise the probe uses the task's unified cgroup (`v2_unified`), even when
the memory controller points to an ancestor. The observer and target must
be direct containerd children of the same Pod. The probe matches full
container IDs or `cri-containerd-<id>.scope`
under a corresponding Kubernetes Pod slice. Ambiguous, incomplete and
over-capacity snapshots (more than 64 direct children) cannot admit a target.
Load with `BPF` and `PERFMON`. On Lifsea with a low locked-memory limit, also
grant `SYS_RESOURCE` to raise it. The helper drops its capabilities after attach.

A running target can be discovered before Pod readiness. GET and watch wake the
worker, and periodic reads retry incomplete kernel observations. In `policy get`,
`automaticDiagnostics` reports `waitingForCgroup` while the target starts and
`failed` with a reason on discovery errors. An inconclusive observation preserves
the existing assignment and deployment for an unchanged policy. Query the Binding
for the current container ID and policy revision. Only `READY` records an
acknowledged deployment. AgentSight must interpret the cgroup ID in the same
kernel hierarchy and enforce file rules in the workload's mount view. Verify
BPF-LSM hook execution on the running kernel separately from discovery.

The `agentsight-cgroup` route uses `AGENTSIGHT_ENFORCER_SOCKET` (default
`/run/agentsight/enforcer.sock`). Keep the socket private to SecCore and the
enforcer. Use a matching trusted client UID and an enforcer running as root
or the daemon UID. This route needs no dashboard token or HTTP server.
Build the AgentSight enforcer with `cgroup-file-guard` and choose one
[registration mode](../../agentsight/docs/design/cgroup-file-protection-interface_zh.md)
for the deployment.

- Leave `AGENT_SEC_POD_CGROUP_DIR` unset to use the eBPF probe. SecCore calls
  `register_observed_cgroup_target` with the kernel boot ID, hierarchy,
  cgroup ID and absolute root level, plus `pod_uid` and the full `container_id`
  under `additional_attributes.kubernetes`. The probe reads ID and depth together.
  Registration and Binding receipts must echo the nested instance identity.
  The generic `target_registration` flag alone cannot establish support.
  A rejected command never selects another route.

  AgentSight supports observed registration on `v1_memory` only, with
  `pod<UUID>/<64-hex-container-ID>` siblings. It checks the target with its
  own BPF probe and requires readable `/sys/kernel/security/lsm` and an actual
  BPF-LSM `file_open` callback. Configure an owner-only `AGENTSIGHT_CGROUP_CONFIG`
  file with `version: 1`, `trusted_uid` and `observed_kubernetes` containing
  `pod_uid`, `view` (absolute workload root in the enforcer) and a positive
  `file_view_generation`. Omit `targets` and `pin_directory`. Container turnover
  within the same Pod and file view needs no edit to that file.
  SecCore rejects a v2 snapshot when Sight advertises only v1.
- Set `AGENT_SEC_POD_CGROUP_DIR` to a read-only cgroup v2 Pod or QoS directory
  with its original basename to use `register_cgroup_target`. In the file
  named by `AGENTSIGHT_CGROUP_CONFIG`, each `targets` entry must specify the
  target identity (`target`), cgroup directory (`directory`) and trusted file
  view (`view`).

Both paths require a trusted workload file view at the enforcer. On container
replacement, the Scope admits the verified new instance in the same transaction
that schedules the old Binding for cleanup. Each Binding reconciles independently.
If a backend reports a registration or Binding conflict, the next verified
observation retries the affected Binding. Protection on the new instance remains
unconfirmed until `READY`. After a missed watch or daemon restart the worker
rechecks existing deployments only after verifying the current instance.

Every deployment attempt, including replay, sends a complete registration.
SecCore verifies the returned identity and uses that response's registration ID
and file view generation for Apply. It never stores or reuses registration
responses. A rejected first Apply can leave a registration without a Binding.
After turnover, v5 Binding queries cannot recover that ID. SecCore reports
`AGENTSIGHT_REGISTRATION_CONFLICT` if Sight still reserves the old root.
Sight b3175f5 counts retired roots toward its eight-root lifetime limit.

During a same-instance update, SecCore confirms the replacement before retiring
earlier deployments by saved Binding UUID. Independently, recovery can retire
a Binding after a recoverable Apply failure if all its deployments are older
than the desired revision. Protection may lapse until the new installation is
ready. Withdrawal checks every remaining deployment, including
failed attempts and `UNKNOWN` entries that may never have reached Apply.
On the v5 socket, a matching `get_binding` or `detach_cgroup_file_policy`
returning `not_found` confirms absence for that UUID. Otherwise SecCore checks
the target and policy and requires a matching detach receipt for the original
registration, UUID and generation. Unconfirmed entries remain for retry.

Registration release is separate. A `not_found` reply to `release_cgroup_target`
confirms that the specified registration no longer exists. If the instance
check or release fails, confirmed withdrawals stand. SecCore checks that the
old instance has retired and no committed policy remains before releasing a
registration found through the old Binding. A conflict alone cannot authorize release.
Without a successor generation, v5 cannot rule out a delayed Apply arriving
after an absence confirmation while the registration is still valid.

SecCore preserves the version-1 file policy, registers the verified kernel
identity, then uses the returned registration and current generation for a
complete replacement. Sight b3175f5 supports one active Binding per registration.
SecCore combines compatible baseline targets in that installation. Protocol v5 carries `command.params.operation`
without an inner version. Check `get_capabilities` on this socket for the
target hierarchy, registration, file resolution, enforcement, descendant
coverage and worker recovery. PID health has a separate capability set.

| Baseline protection | Required cgroup capabilities | Apply mode |
|---|---|---|
| Cedar read or ordinary write, exact file or same-mount tree | Corresponding `cgroup.read` or `cgroup.write`, plus `file_syscalls` in `cgroup.coverage_modes` | Explicit `coverage_mode=file_syscalls` for the whole revision |
| Delete, including native JSON | `cgroup.delete` plus `exact_file_delete_protection` or `directory_tree_delete_protection` as applicable | Default `full` for deletion alone. Mixed policies also require the read/write checks above. |

Missing capabilities reject the revision before registration. A matching
`enforced` receipt must confirm the selected mode, `policy_committed` and
`coverage_ready`. Check the current Binding after every change. In
`file_syscalls` mode, `READY` covers ordinary file calls. Existing mappings,
asynchronous I/O and previously authorized in-flight requests remain outside
that guarantee. Audit and continuity across a full sidecar exit are separate.
Before downgrading, withdraw these policies and confirm detachment while
the client and enforcer still understand the stored coverage mode.
Back up the policy database before first startup. The upgrade to version 6
preserves previous cgroup Bindings as whole-cgroup rules. Restore a consistent
pre-upgrade backup before starting an older daemon that cannot open version 6.

## Scope deletion and Binding lifecycle

Deleting a Scope atomically marks it `DELETING` and closes child admission, then
cancels/joins discovery and requests deletion of every owned Binding. Existing
Reconciler workers serialize target calls, preserve observations from an in-flight
Apply, and clean all known or uncertain deployments. An old Apply cannot restore
`READY` over deletion intent. Once discovery has stopped, removing the last owned
Binding after confirmed cleanup also removes the Scope and its snapshots. A deleting
Scope with no Bindings is removed when discovery stops. Active Scopes remain when
process exit leaves them without Bindings.

The daemon retries recoverable deployment and cleanup failures. Scope and Binding queries remain available while cleanup is pending.

Bindings start at internal `bindingRevision:1`. Scope/instance lifecycle drives
`PENDING_APPLY` -> `APPLYING` -> `READY` and `PENDING_DELETE` -> `DELETING` -> removal.
Permanent or exhausted failures remain queryable. Reconciler CAS, serial execution,
retry budgets and lower-level changed-spec revision regression coverage are retained;
there is no public changed-spec Binding mutation. Queue notifications carry only IDs.

Retry counts and timers remain process-local and reset on restart. SQLite preserves
status versions, deployment responsibility, discovery pins and stop barriers. WAL
with synchronous FULL protects committed local state; remote operations still depend
on the Client's idempotency and absence contract. Local SIGKILL tests use an external
mock ledger; they do not establish physical power-loss or real PEP/kernel guarantees.
The Adapter translates the saved general rules on every Apply attempt, preserving
rule order and per-rule reasons. File-deletion rules lower to unlink DSL; real
delete-only kernel behavior remains subject to the backend operation mapping.

Dependency sources, TLS/unsafe boundaries and release audit requirements are
recorded in [DEPENDENCIES.md](DEPENDENCIES.md).

Run the workspace validation from this directory:

```bash
cargo test --workspace
cargo clippy --workspace --all-targets -- -D warnings
cargo fmt --all -- --check
```

## Shared scan lifecycle

Scan handlers now receive `asc-daemon-core::ActionService`; production runtime
registration lives in `apps/asc-daemon/src/actions.rs`. The process constructs one
shared finalizer with security-event, telemetry and diagnostic outputs. Each scan
invocation automatically finalizes; handlers and capabilities do not own sinks.

`asc-telemetry` provides the V1 scan field allowlist and policy gates;
`asc-event-sink::telemetry::TelemetryWriter` appends only to an existing uploader-owned
file. Audit JSONL/SQLite and telemetry attempts remain synchronous and independent.
Code Scan, PII Scan and prompt scan share this lifecycle. PII parameters and normalized business
metadata enter the typed `ActionService`; authorized parameter rejection uses
`Invocation.reject` and the same finalizer. Telemetry retains only allowlisted
scalars, including PII verdict and elapsed time, independently of audit output.
Other scan capabilities add their own identities and projections when implemented.

See the [implementation, compatibility and acceptance record](../docs/design/RUST_SECURITY_CORE_EXECUTION_ARCHITECTURE_zh.md#54-已实现的共享生命周期)
for the exact scope, executable checks, deferred work, and rollback procedure.

## Native OpenTelemetry tracing

This is the first OTel integration. V1/V2 refer to the Python/Rust product
implementations, not OTel generations. Existing `--trace-context` JSON and record
metadata remain supported inputs. `bind_trace_context_input` maps the former into
the unified OTel Context. Caller-supplied opaque trace/invocation labels retain
their correlation meaning separately from SDK TraceId/SpanId.

`asc-observability` supplies the current OTel Context, five Agent baggage fields,
read-only correlation snapshots and a process-owned `runtime` feature. CLI/client,
daemon and PAP spans share SDK identity. A raw UDS caller that omits
context gets a fresh daemon root. Missing Agent metadata is allowed for ordinary
PAP calls; future observability consumers call `validate_metadata` when required.
Adapters for the existing V1 record input use `bind_metadata(parent, value, kind)` with `AgentRun`,
`ModelCall` or `ToolCall`. It validates the record's own V1 metadata before replacing
session/run/call/tool fields: missing required fields fail even if the parent has
them; omitted/null optional fields clear inherited values. Trace parentage,
request correlation, compatibility labels and independent agent attribution remain.
Metadata extras are ignored per hook schema; `agent_name` comes from trace-context
or the native carrier. Ordinary child-context propagation continues to inherit.
The production runtime uses a real SDK with fixed `AlwaysOff` sampling for local
correlation. IDs, parentage and baggage remain available; no exporter is installed.

Existing caller input remains flat JSON; put this bootstrap option before command
names and before other options' non-option values, matching the V1 parser:

```bash
agent-sec-cli --trace-context '{"agent_name":"openclaw","session_id":"session-123","tool_call_id":"tool-1"}' \
  --socket /run/agent-sec-core/daemon.sock policy list
```

A native upstream parent may be supplied alongside it:

```bash
agent-sec-cli --trace-context '{"session_id":"session-123"}' \
  --otel-context '{"version":1,"traceparent":"00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01"}' \
  --socket /run/agent-sec-core/daemon.sock policy list
```

The current release exposes no OTLP exporter or exporter configuration. `OTEL_*`
export, sampling and batch settings cannot enable export or change the fixed
local sampling policy. No Collector, HTTP client or exporter worker is created.

| Variable | Behavior |
| --- | --- |
| `RUST_LOG` | Default warn; `info` enables bounded JSON correlation diagnostics on stderr; `off` suppresses these records without disabling context |
| `AGENT_SEC_INVOCATION_ID` | Optional caller-supplied invocation label; never automatically generated |

Service resources use `asc-daemon` / `agent-sec-cli` and the build package version.
Each runtime owns one diagnostic worker with a 64-record queue and a 32 KiB
per-record limit (2 MiB queued payload). It also handles daemon startup warnings
and operational errors, independently of `RUST_LOG`. Reconciliation, JSONL and
SQLite library warnings use the `asc_process_diagnostic` tracing target, routed
to the same writer without a synchronous fallback. Library hosts must install a
subscriber; the libraries do not create threads or initialize the SDK. Producers never wait for
stderr I/O; overflow, oversized records, worker creation failure and sink failures
lose diagnostics. There is no per-second rate limit; the stderr consumer owns
retention and rotation. CLI draining waits at most 50 ms; daemon draining shares
the additional 2 s provider shutdown budget after service/runtime shutdown.
`init_runtime` is called once from main. Subscriber conflicts or invalid SDK
identity fail before business work with exit 1; `otel: <reason>` is best effort,
using a bounded worker even before successful runtime initialization.
The process panic hook also queues only `runtime: panic`, without payloads;
unwind/abort behavior is unchanged.
CLI help, usage, errors and business results retain synchronous output semantics.
These required outputs can wait for their consumer; the diagnostic queue is not a
lossy replacement for business output.

Native requests support optional `traceContext` (version 1, optional string
`traceparent`, `tracestate`, `baggage`) and `compatibility` (version 1, optional
`traceId`, `invocationLabel`). The new CLI requires a daemon supporting this
carrier; pre-carrier daemons are outside the supported version matrix. Deploy
server first; a client never retries without context after rejection. Regular
RPCs inject a carrier even without tracing flags. The preserved `--trace-context`
input and explicit `AGENT_SEC_INVOCATION_ID` can affect wire attribution/labels. Requests have separate 4 MiB business and 32 KiB
propagation budgets; response capacity remains 4 MiB, including LF.

Business functions use `tracing::info_span!` or `#[tracing::instrument(skip_all)]`;
names are defined at each callsite. For a task/thread boundary, capture
`asc_observability::Context::current()`, bind a fresh child using `parent_span`,
and instrument the future. Do not hold an entered span/Context guard across await.
Consumers call `snapshot()` inside the scope, then persist that read-only snapshot
independently of span sampling/export. This package does not implement event
storage or local trajectory reconstruction.

Validation and rollback: [OTel acceptance](../docs/design/V2_OTEL_ACCEPTANCE_zh.md).

The AgentSec UDS adapter accepts up to 16 KiB of encoded baggage, preserving all
five 256-code-point values. Non-ASCII bytes must be percent-encoded; using fewer
ASCII escapes does not reduce their size. Receivers supporting only the W3C
8192-byte interoperability minimum may drop larger headers; the locked SDK's
standard BaggagePropagator drops them whole. Cross-service forwarding must define
its own budget/compatibility contract before use. The local adapter does not
silently shrink original metadata to meet another receiver's limit.

After building the V2 workspace, run the cases from the component directory:

```bash
PATH="$PWD/v2/target/debug:$PATH" uv run --project agent-sec-cli pytest tests/v2/e2e/test_otel_e2e.py -v
```

These tests require Linux, UDS, loopback TCP and subprocess support. Missing
binaries on PATH or unavailable sockets fail; only the root-inapplicable non-root
authorization case explicitly skips. The existing `make test-e2e-rpm-v2` target
also collects these cases against installed binaries. Source-built process tests
do not establish RPM/systemd acceptance. Storage-fault cases verify that blocked
stderr cannot prevent scanning, independent audit writes or shutdown.
