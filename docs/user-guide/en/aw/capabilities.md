# AW capability support matrix

[中文版](../../zh/aw/capabilities.md)

Both SDKs support application-confirmed attach/detach; see [cooperative control](../../../developer-guide/en/aw/deployment/native-sdk.md#cooperative-attach-and-detach).

Application-owned QwenPaw Apps can use the [Python SDK](../../../developer-guide/en/aw/deployment/python-sdk.md); its public middleware coverage is documented separately.

Application-owned Qoder Queries can use the [TypeScript SDK](../../../developer-guide/en/aw/deployment/native-sdk.md) with explicit native fallback. Its public-Hook coverage and acceptance are listed separately from resident `aw run`.

Application-owned resident Claude and Pi workers can also publish an SDK attach listener. The controller attaches each worker by PID before protected work begins. These entries always require AW and cover configured `input.submit`, `tool.before` (including `replace_input`) and `tool.after` (including `replace_result`). Lifecycle support for each entry is listed below. A Claude worker whose native cleanup cannot be confirmed is terminated with its process group. Pi strict result protection follows the managed 0.84.2–1.5.2 release range. [Claude Python worker](../../../developer-guide/en/aw/agents/claude-sdk.md) · [Pi TypeScript worker](../../../developer-guide/en/aw/deployment/native-sdk.md#pi-worker-integration)

AW shares tool checks, result processing and custom rules across Agents. Adapters connect these capabilities to native tool execution. See the [Agent index](../../../developer-guide/en/aw/native-agents.md) for versions and setup.

Use the `sdk/application` profile to install framework-free input, tool and lifecycle
boundaries in Python or TypeScript, including opt-in `replace_input`,
`replace_result` and `withhold_result` (strict streaming replacement or
withholding requires bounded buffering). Select the lifecycle events when
creating a `LanguageSource`, then call the corresponding `SourceSession` methods
from the application's native boundaries. The application adopts the returned
`turn.stop` decision before allowing the turn to end.
Applications that own model dispatch can opt into [model checks](../../../developer-guide/en/aw/deployment/native-sdk.md#check-each-model-send)
and must honor `block` before every send, including retries.
[Runtime SDK integration](../../../developer-guide/en/aw/deployment/native-sdk.md#framework-free-integration)

Python applications using an SDK build that includes `aw_sdk.profile_source` can
declare call sites for `session.start`, `input.submit`, `tool.before`, `tool.after`,
`turn.stop` and `session.end`. `ProfileSource.probe()` checks the profile and rejects
unsupported events. Call `install()` and `verify()`, then await `activate()` for a
direct connection or use `cooperative=True` with `aw connect --sdk-pid`. Bind each
business request with `async with profile.request()` or pass its existing SDK session.
Use iterator call shapes for lazy results. A buffered stream delivers the checked
items only. Tool inputs require a JSON object or its JSON string encoding. Writable
paths traverse built-in dictionaries, lists and tuples. Stored object attributes
remain available for read-only mappings.

## Hook support matrix

✓ Declared with contract coverage; × unsupported. Most Adapters replace authorized text slots while preserving native envelopes and failure status. Codex has a narrower model-text contract described below.

<!-- aw-regression-matrix:start -->
| Agent | `tool.before` / `observe` | `tool.before` / `block` | `tool.before` / `replace_input` | `tool.after` / `observe` | `tool.after` / `replace_result` | `compact.before` / `observe` | `input.submit` / `observe` | `input.submit` / `block` | `model.before_request` / `observe` | `model.before_request` / `block` | `security.violation` / `observe` | `security.violation` / `block` | `session.end` / `observe` | `session.start` / `observe` | `turn.stop` / `observe` | `turn.stop` / `block` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `agentscope` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | × | ✓ | ✓ | × |
| `claude-sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | ✓ |
| `codex` | ✓ | ✓ | × | ✓ | ✓ | × | ✓ | ✓ | × | × | × | × | × | ✓ | ✓ | × |
| `deepseek-harness` | ✓ | ✓ | × | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | ✓ | ✓ | × | ✓ | ✓ | × |
| `hermes` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `openclaw` | ✓ | ✓ | × | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `pi` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `qoder` | ✓ | ✓ | ✓ | ✓ | ✓ | × | ✓ | ✓ | × | × | × | × | ✓ | ✓ | × | × |
| `qoder-sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | × | × |
| `qwenpaw` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | × | ✓ | ✓ | × |
| `sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | ✓ | ✓ | ✓ | ✓ |

> `agentscope-factory-approvals` (2.0.6) · `OpenAIChatModel(stream=False), local Toolkit` · `permission.request / ask`, `tool.before / ask`

> `claude-resident-approvals` (Python 0.2.88 / CLI 2.1.161) · `bash` · `permission.request / ask`, `tool.before / ask`

> `hermes-gateway-approvals` (0.23.1) · `terminal` · `permission.request / ask`, `tool.before / ask`

> `openclaw-exec-approvals` (2026.9.6) · `exec` · `tool.before / ask`

> `pi-worker-approvals` (0.84.2, 1.3.0, 1.5.2) · `bash` · `tool.before / ask`

> `qwenpaw-tool-approvals` (2.2.2.post1 / AgentScope 2.0.10) · `Toolkit / MCP Driver` · `permission.request / ask`, `tool.before / ask`

> `qoder-bash-approvals` (SDK 1.0.56 / Worker 1.1.78) · `bash` · `permission.request / ask`, `tool.before / ask`

> `deepseek-cordis-approvals` (0.2.1-rc.5) · `bash` · `permission.request / ask`, `tool.before / ask`

> `codex-gateway-approvals` (0.166.0) · `exec_command, apply_patch` · `permission.request / ask`, `tool.before / ask`
<!-- aw-regression-matrix:end -->
`tool.before` can observe or block; `tool.after` can observe or replace results through a structured Provider. Boolean scripts and native commands cannot request result replacement.
Configuration can [select steps by tool](configuration.md#select-tools-for-a-hook-step); native permissions and denial retain precedence.
Qoder CLI has no failed-tool Post callback integration. Codex CLI 0.163.0 and
0.166.0 have been verified for ordinary model-visible text replacement through
PostToolUse with Code Mode disabled (0.166.0 also requires a static direct-tool model catalog for replacement or failure withholding)
and no peer PostToolUse Hooks; this does not protect prior capture, telemetry or
Hook failures. Local app-server stdio has the same verified effects when its
trusted client keeps thread and turn cwd and configuration unchanged. The 0.166.0
gateway launch enforces fresh fixed-cwd threads and supports a separate credential
check at model egress. Shell and MCP notifications can contain raw output. See the
[Codex guide](../../../developer-guide/en/aw/agents/codex.md). See each Agent
page for result types and callback limits.
Codex 0.166.0 also supports late attachment to an application-owned local
Responses gateway worker. Protected threads wait for AW Ready. The same five
native Hooks and ordinary model-result limits apply. [Worker setup](../../../developer-guide/en/aw/agents/codex.md#attach-after-app-server-initialization)

Required Codex `tool.before` rejects other native PreToolUse Hooks because they
can rewrite arguments after AW checks them. Optional checks cover original input.

`input.submit` supports observation and blocking before model dispatch in ordinary
resident Qoder SDK and QwenPaw launches, Claude SDK foreground/resident factories,
Pi workers, AgentScope factory replies DeepSeek Harness and local Codex CLI headless turns.
Submission policy uses complete text and session/turn identities.
Claude accepts strings or a single async text message and closes rejected/cancelled
inputs before reuse. Pi requires a `runWorker` factory and literal interactive text;
media, `input`/`context`/`before_provider_request` extension handlers, expanded slash
commands and queued/alternate ingress are rejected when checking is enabled.
Pi also rejects direct callback rewrites of user messages or serialized provider
requests. DeepSeek rejects submissions with non-text content when this check is
configured; its Web, SDK and ACP input paths still need native acceptance.
Restricted reloadable mode and Adapters without this capability reject this event.
AgentScope 2.0.6 accepts native user `Msg` text via `reply` / `reply_stream`; see its
[input contract](../../../developer-guide/en/aw/agents/agentscope.md#check-user-input-before-a-reply).
See [submission checks](security.md#check-user-submissions).

Tool PII is verified with Qoder SDK 1.0.56 / Worker 1.1.78 ordinary resident
Queries and QwenPaw 2.2.2.post1 / AgentScope 2.0.10 App replies. Input checks precede
tool dispatch; output checks scan the complete result and replace one authorized
text slot after checking retained fields. Required failures withhold delivery.
QwenPaw buffers selected tool streams before SSE/model delivery. Qoder SDK's
restricted `--reloadable` mode rejects result replacement. Multi-block/media,
managed MCP and background PII result delivery require separate acceptance.
See [PII policy setup](security.md#check-tool-pii-with-qoder-sdk-or-qwenpaw) and
[runnable native cases](../../../../contribute/en/aw/testing.md#tool-pii-acceptance).

For [Qoder SDK foreground Bash failures](../../../developer-guide/en/aw/deployment/native-sdk.md#configuration-driven-qoder-integration),
the Worker clips diagnostics longer than 10,000 UTF-16 code units, including
the exit header. A selected replacement check then fails. With `best_effort`
the original result can reach the model.

Qoder SDK foreground `Read` text results support PII replacement of file content while preserving file metadata. Image and other non-text Read results require separate acceptance.

Qoder SDK 1.0.57 / Worker 1.1.81 also supports a required final result gate for one foreground Bash Query on Linux arm64/x64. It checks post-Hook text before native request encoding; unsupported transports, extra context turns and runtime builds fail closed. See [setup and scope](../../../developer-guide/en/aw/agents/qoder-sdk.md#final-tool-result-gate).

### 16-Hook coverage by Agent

Legend: `o` observe, `b` block, `ri` replace_input, `rr` replace_result, `a` ask, `×` unsupported.

Generated from [tests/regression-matrix.json](../../../../src/aw/tests/regression-matrix.json); it shows declared default profiles, not conditional profiles or native-adoption certification.
`runtime.observed`, `runtime.exited` and `coverage.changed` are produced by AW (Service/AgentSight), not by Agent adapters, and are therefore not listed.

<!-- aw-hook-coverage:start -->
| Agent | `session.start` | `input.submit` | `tool.before` | `tool.after` | `permission.request` | `compact.before` | `compact.after` | `subagent.start` | `subagent.stop` | `turn.stop` | `session.end` | `model.before_request` | `security.violation` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `agentscope` | o | o b | o b ri | o rr | × | o | × | × | × | o | × | × | × |
| `claude-sdk` | o | o b | o b ri | o rr | × | o | × | × | × | o b | o | × | × |
| `codex` | o | o b | o b | o rr | × | × | × | × | × | o | × | × | × |
| `deepseek-harness` | o | o b | o b | o rr | × | o | × | × | × | o | × | × | o b |
| `hermes` | o | o b | o b ri | o rr | × | o | × | × | × | o | o | × | × |
| `openclaw` | o | o b | o b | o rr | × | o | × | × | × | o | o | × | × |
| `pi` | o | o b | o b ri | o rr | × | o | × | × | × | o | o | × | × |
| `qoder` | o | o b | o b ri | o rr | × | × | × | × | × | × | o | × | × |
| `qoder-sdk` | o | o b | o b ri | o rr | × | o | × | × | × | × | o | × | × |
| `qwenpaw` | o | o b | o b ri | o rr | × | o | × | × | × | o | × | × | × |
| `sdk` | o | o b | o b ri | o rr | × | o | × | × | × | o b | o | o b | × |
<!-- aw-hook-coverage:end -->

## Lifecycle boundaries

Session Hooks observe native boundaries. `turn.stop` can observe a terminal turn
or check an attempt before native finalization, depending on the Adapter. The
audit record keeps the stop or end reason supplied by the boundary alongside
the session, turn and available task and process identities. The Service
records the outcome of the policy step separately from the native result.

| Entry | Lifecycle boundary |
| --- | --- |
| Qoder CLI | Managed TUI with fixed policy on 1.1.64 and 1.1.91 also observes `compact.before`. Ordinary managed launches and pre-installed `aw instance setup` hooks deliver native `SessionStart` and `SessionEnd` observations. Pre-installed hooks require a service that advertises session hook support. Restart an older service with the matching AW build before starting Qoder. The pinned Stop payload lacks a turn ID. Explicit `aw run --reloadable` and running TUI attachment use these boundaries for readiness and cleanup. |
| Qoder SDK | Ordinary managed Queries observe native session start and end. The application-owned public-Hook bridge observes session starts. The restricted reloadable and final-result profiles exclude these routes. |
| Claude SDK | Python foreground and resident factories check the native `Stop` callback for an active SDK turn. A block asks Claude to continue with the Provider's reason. The SDK `init` message and confirmed disconnect supply session boundaries when the consumer receives the native session ID. These entries cover the Python SDK profile. Repeated Stop deliveries with the same native control request ID share the turn’s decision. A new request ID, including a follow-up after a veto, runs the policy again. |
| QwenPaw and AgentScope | Ordinary replies observe the native `ReplyEndEvent`, including interruption and iteration limits. A resumed reply uses the native reply ID. Both adapters also observe the first admitted `on_reply` for each distinct native session ID. |
| Hermes | Managed chat, dedicated native Gateways and SDK Gateways observe `session.start` on `on_session_start`, `turn.stop` on `on_session_end` with a turn ID, and `session.end` on `on_session_finalize`. A dedicated native Gateway selects lifecycle events at startup. Idle policy updates can change their observer steps. Reloadable local chat retains its tool and input boundaries. SDK session-start observation requires `plugins.hook_callback_timeout: 0`. |
| Pi | Factory creation and disposal report the session. The native Agent's `turn_end` reports the model's stop reason, including errors and cancellation. |
| OpenClaw | Verified bundle, ordinary Gateway. Native session hooks report start and end. The initial `before_agent_finalize` observes a stop request with a turn or run ID. |
| Codex | Managed `exec` and local stdio `app-server` on 0.163.0 and 0.166.0 also observe `compact.before`. Trusted commands observe `SessionStart` and the initial `Stop`. Codex 0.163.0 and 0.166.0 also report native `SessionEnd` for `exec --ephemeral`. Set `session.end.budget_ms` to 1–1000 ms to fit Codex’s three-second shutdown limit. Enable the desired events, run `aw connect` and review the new native Hook definitions. |
| DeepSeek Harness | The Cordis SDK Bridge observes the first admitted Task per session ID. In managed launches the Agent creation callback and committed `turn/end` record report native lifecycle with the committed turn reason. The pinned headless runtime provides no session-end receipt during shutdown. |

### Observing a host-owned session close

`session.end` reports that the owner successfully closed one active session.
Configure `effects: [observe]` and `on_error: report`. The owner decides when
the session is closed and may retain its history. Keep the known close reason,
or use `unknown` when the owner supplies none. A failed observation is a
reporting error after close. Retrying the close operation can affect a newly
resumed session.

| Coverage across the ten built-in frameworks | Verified scope |
| --- | --- |
| Default adapters | Six support `session.end / observe`: Claude SDK, Hermes, OpenClaw, Pi, Qoder CLI and Qoder SDK, on the entries described above. |
| Including a verified host integration | Count each framework once. A host that owns an additional close boundary may report it through `sdk/application`; the generic SDK by itself adds no framework to this count. |

Use the existing `SourceSession.sessionEnd` (TypeScript) or `session_end`
(Python) after the owner's successful transition and before releasing its AW
scope. A host that resumes a session ID assigns a fresh `sessionEpoch` /
`session_epoch` at activation and retains it for that active session. Send the
same value on start, close and redelivery within that scope. A repeated close
cannot invoke the Provider twice; a direct duplicate callback can receive a
terminal-receipt error. A later activation can close independently. Pair an
SDK using the epoch field with an AW service that accepts it.

For AgentScope and QwenPaw, the application must own an explicit close boundary;
reply completion, object disposal and deletion of a chat mapping are insufficient.
A deployment without such a transition has no close signal. Verify first close,
duplicate delivery and a second close after resuming the same ID before counting
an integration.

## 16 common Hooks

Public Provider Hook status; see the matrix above for effects supported by each Adapter.

| Hook | Status |
| --- | --- |
| `session.start` | Observe in the lifecycle entries above |
| `input.submit` | All ten adapters support observe and block on their documented text entry points. OpenClaw requires the verified 2026.9.6 foreground Gateway. |
| `tool.before` | Implemented |
| `tool.after` | Implemented |
| `permission.request` | Available on the interactive profiles listed above |
| `compact.before` | The application SDK can observe an attempt before compaction. See the profile matrix for native coverage. |
| `compact.after` | Metadata contract defined; awaiting native profile verification. |
| `subagent.start` | Planned |
| `subagent.stop` | Planned |
| `turn.stop` | Observe in the lifecycle entries above. Block in Claude Python and explicit SDK integration |
| `session.end` | Observe in the lifecycle entries above |
| `model.before_request` | Explicit `sdk/application` senders support `observe` and `block`. Built-in Agent adapters await verification. |
| `runtime.observed` | Planned |
| `runtime.exited` | Planned |
| `security.violation` | Implemented for pinned DeepSeek Harness 0.2.1-rc.5; experimental for verified OpenClaw 2026.9.5–2026.9.7 Gateway builds with explicit OpenAI-completions; supports observe and block |
| `coverage.changed` | Planned |

Claude SDK conditionally admits final `security.violation` checks for exact
Python/TypeScript SDK / bundled CLI builds. The private runtime gate checks serialized
Anthropic tool results after Post callbacks; required policies reject unknown
builds. See [Claude final-result limits](../../../developer-guide/en/aw/agents/claude-sdk.md#final-tool-result-security-boundary).

OpenClaw final checking requires an exact build and a foreground, non-reloadable
Gateway. The static grid above describes ordinary launches. The final check
inspects the model request after native result and payload transformations;
unknown builds or paths reject the required policy. See the
[OpenClaw integration limits](../../../developer-guide/en/aw/agents/openclaw.md#final-tool-result-checks).
Qoder SDK 1.0.55/1.0.56 retain only the late-Post counterexample and ordinary
Hook coverage. The verified 1.0.57 / Worker 1.1.81 foreground legacy profile
provides final checking on Linux arm64/x64 as described above.

## Skill checks

Qoder SDK 1.0.56 / Worker 1.1.78 and QwenPaw 2.2.2.post1 / AgentScope 2.0.10
support local Skill checks through `tool.before` in ordinary resident mode.
The sec-core Provider's `check_skill` validates the actual resolved source;
refusal stops instructions before model delivery. `--reloadable` and interactive
`ask` are unsupported for this operation. See [setup and source limits](security.md#check-skills-before-loading).
Native acceptance is registered as `skill-ledger` for both adapters, with the
QwenPaw `skill-objects` suite covering native duplicate selection, source pinning
and cancellation in the [native matrix](../../../../src/aw/tests/native-matrix.json).

Standalone AgentScope 2.0.6 reuses the same Toolkit resolver. Its native
`skill-objects` and `skill-provider` suites cover selection, pinning, cancellation
and instruction withholding with a controlled Ledger CLI/model endpoint.

Hermes local chat supports directory-based `skill_view` through the same
`tool.before` check. See [Hermes Skill sources](../../../developer-guide/en/aw/agents/hermes.md#skill-trust)
for native selection and source limits.

Pi Coding Agent/Core matching releases from 0.84.2 through 1.5.2 also check local `/skill:name`
submissions through `input.submit`. The selected directory content is fixed before
Ledger validation; prompt and PII checks inspect the final expanded text.
See [Pi setup and limits](../../../developer-guide/en/aw/agents/pi.md#validate-skill-submissions).
Native `skill-objects` and `skill-input` suites cover selection, source changes,
trust refusal, cancellation and actual model delivery.

## Task-private credentials

AgentScope SDK 2.0.6 factory replies support application-owned private leases.
Tools explicitly consume their execution environment; public Hooks and model
results receive the redacted view. Acquisition, tool drain and revocation keep
policy updates busy. See [factory setup and cleanup limits](../../../developer-guide/en/aw/agents/agentscope.md#task-private-tool-credentials).
Native acceptance is registered as `private-lease` and `private-native` in the
[native matrix](../../../../src/aw/tests/native-matrix.json).

## MCP and policy updates

Python and Node.js applications can apply AW policy to existing MCP client calls
by selecting a builtin profile at startup. A before-tool rule can block the
request or rewrite the arguments sent to the server. An after-tool rule can
redact the first text field (`content[0].text`) and withhold the result if its
provider fails. Other content blocks and structured results require their own
policy boundary. [Supported versions and setup](../../../developer-guide/en/aw/deployment/native-sdk.md#builtin-instrumentation-profiles)

| Entrypoint | Managed MCP | Idle policy updates |
| --- | --- | --- |
| Qoder SDK | In-process handlers with Query identity | Ordinary or prepared native factory; all Queries must close |
| QwenPaw App | Explicitly wrapped MCP client calls | Ordinary or prepared native App; all replies and cleanup must drain |
| AgentScope SDK | Exposed native tool callbacks | Ordinary or prepared native factory; reply, tool and Scope cleanup must finish |
| Claude SDK resident | In-process handlers; single-text result compression, `report` faults keep the original result | Prepared native factory; all clients must disconnect and finish cleanup |
| Pi SDK | MCP clients exposed as managed custom tools | Prepared native worker factory; all sessions must close |
| OpenClaw Gateway | Exposed native tool callbacks | Prepared native Gateway; successful run completion and drained tool callbacks |
| Hermes local chat | Exposed native tool callbacks | Prepared native chat; confirmed completed turn and drained callbacks |
| [Hermes Gateway](../../../developer-guide/en/aw/agents/hermes.md#run-a-native-gateway-with-background-attachment) | Native in-process tool callbacks | After protected turns and their workspace bindings drain |
| Qoder CLI | Exposed native tool callbacks | Prepared native TUI/print; TUI also supports pre-request attachment or `--reloadable`; requests and cleanup must finish |

Each native startup route requires the framework's documented preparation. SDK
applications retain their AW factories; OpenClaw, Hermes and QwenPaw require
one-time startup setup and a restart. Qoder TUI uses its existing exclusive-profile
attachment before the first request. An unprepared running process has no ready
AW instance. With that boundary installed, `aw update --agent TARGET`
loads the default `aw.yaml` after the relevant work drains. Ordinary `aw run`
Pi, Claude SDK, OpenClaw and Hermes keep their existing restart requirement.
Qoder SDK and QwenPaw retain restricted `--reloadable` modes; QwenPaw also
retains its restricted external-attachment route. See [policy updates](../../../developer-guide/en/aw/deployment/policy-updates.md)
for the supported entrypoints and cleanup limits.
Configure MCP security checks for actual input semantics; see [Qoder SDK / QwenPaw MCP wiring](../../../../src/aw/docs/design/en/adapters/structured-mcp.md) and [Claude SDK MCP wiring](../../../../src/aw/docs/design/en/adapters/claude-mcp.md).

Qoder SDK applications can also integrate pinned Bash credential consumers, Worker
imports and declarative role assets. Setup and permission requirements are in the
[Qoder SDK guide](../../../developer-guide/en/aw/agents/qoder-sdk.md#native-bash-command-consumers).

Qoder SDK supports native configuration and one-shot prewarming with unmodified
SDK/Worker files. Checks observe public Hook input; later native argument rewrites
are outside the final-input guarantee. See [native configuration](../../../developer-guide/en/aw/agents/qoder-sdk.md#native-configuration) for MCP, Pilot and coverage limits.

## Boundaries

- DeepSeek Harness 0.2.1-rc.5 can mask both foreground bash stdout copies and withhold the entire result on a strict output fault before tool observers and model delivery. [DeepSeek Harness](../../../developer-guide/en/aw/agents/deepseek-harness.md)
- Hermes 0.23.1 at the verified revision supports `tool.after` with `on_error: withhold_result`. A failed strict check replaces the model-bound result with `AW result withheld` before it enters tool history. Earlier tool side effects persist.
- Ordinary Qoder SDK and QwenPaw accept Post failure action `withhold_result`, withholding delivery and stopping subsequent dispatch. Existing tool side effects remain.
- AgentScope 2.0.6+ accepts Post failure action `withhold_result` for tool.after: a failed strict check replaces the unchecked native result with an error-state placeholder at the end of the middleware chain, so other after hooks still observe the original result. Admitted only when the bridge supports result replacement.
- Pi managed tool.after steps with `on_error: report` keep the checked original result when a Provider or transport fault occurs, and the same session continues with its next prompt. Before-tool faults, post-tool `block`/`withhold_result` faults, cancellation, identity and cleanup failures still stop the task. Input refusal and blocking input-check faults reject that prompt and allow another prompt after cleanup.
- Claude SDK resident `tool.after` steps with `on_error: report` keep the original result and continue model calls for audited, recoverable Provider failures. This covers native HTTP MCP text and `structuredContent` results and built-in tools such as Bash. An unconfirmed pre-tool check denies the affected call. Managed SDK MCP converts invalid handler results to tool errors before `tool.after`. The same client accepts another task after callbacks drain. Identity/scope failures, cancellation, lifecycle/cleanup failures, invalid native responses, unknown transport details and audit failures remain fail-stop. `on_error: block` and native security denial retain their blocking semantics. See [resident deployment](../../../developer-guide/en/aw/deployment/resident.md) for the recoverable categories. Post checks cannot undo an executed tool.
- The Hook matrix lists the public Provider events and effects for each Adapter. Use the lifecycle boundaries above to select a supported launch mode for session and turn events.
- AW enforces policy through native Hooks. Deploy OS sandbox isolation separately.

The matrix is generated from the [regression manifest](../../../../src/aw/tests/regression-matrix.json). The [native manifest](../../../../src/aw/tests/native-matrix.json) records pinned versions and coverage; see [contributing](../../../../src/aw/CONTRIBUTING.md) for validation.

Framework releases use the [native integration checks](../../../developer-guide/en/aw/native-agents.md). The recorded test baselines identify reproducible validation inputs; other releases can use the same native contracts.


The configuration-driven QwenPaw SDK plugin admits at the first reply for a session observer, at input submission for input checks, or at the first tool for tool-only policies. Configured input checks wait before model dispatch;
tool-only policies let model inference overlap AW attachment, then fix the Scope
before native tool entry. The required resident path retains result withholding
and native cleanup. `AfterOnlyPlugin` keeps its narrower compatibility contract.
Pinned native suites cover after-only, before-only and input-only configurations
on QwenPaw 2.2.2.post1 / AgentScope 2.0.10. See
[Python SDK deployment](../../../developer-guide/en/aw/deployment/python-sdk.md#install-and-integrate).

## Native configuration loading

The common native-loader API and offline source-reference editor preserve
original files and keep declaration, load, admission and activation distinct.
Required deterministic consumer tests cover unknown native fields, source order,
credential references, updates and covered-call failures. Built-in Adapter
source selection and native configuration restrictions remain documented in
their Agent guides; this API alone does not remove them or certify business SDK
acceptance. See [configuration](configuration.md#record-native-configuration-sources).

### Claude SDK native configuration

| Native capability | Compatibility | AW boundary |
| --- | --- | --- |
| Default discovery, user/project/local sources and inline/file settings | Preserved through the SDK loader | Existing files and source precedence stay native |
| Resident model endpoint in native settings | Anthropic Messages upstream follows effective native settings | A confirmed session route sends model responses through AW before queries are accepted |
| Project Skills and local plugins | Preserved; native CLI discovery tested | Internal commands require separate coverage evidence |
| CLI-loaded settings/project/plugin argument rewrites | Native rewrites are available on ungoverned tools | Explicit enforced before checks deny guarded tools with matching settings hooks after the Provider check. Separately loaded plugin hooks retain public-Hook coverage |
| SDK, HTTP and stdio MCP configuration | Preserved without protocol conversion; HTTP tenant header tested | Native tool callbacks support observation and before policies; HTTP MCP tool.after compression replaces the model-visible string (structuredContent serialization or single text block) in the next model request; a report fault keeps the original projection |

The regular factory regression covers original options and unknown settings fields.
Pinned native acceptance covers settings/Skills, plugin commands and HTTP MCP.
Bash text replacement and explicit resident SDK MCP single-text replacement retain
their existing limits. Runtime and callback composition restrictions are listed in
the [Claude SDK guide](../../../developer-guide/en/aw/agents/claude-sdk.md).

On the verified SDK 0.2.88 / CLI 2.1.161 baseline, native `disableAllHooks: true`
disables settings Hooks while registered SDK AW callbacks still run. When only an output check is configured, settings hooks can rewrite tool input.

The configuration-driven Qoder SDK bridge uses public native Hooks and cooperative
PID attachment. With `session.start` and `input.submit` disabled, model inference
can begin before attachment and first-tool admission fixes the Scope.
The `qoder-public-hooks` profile supports
input and tool-before observation and blocking, plus tool-after observation and
replacement of a supported `PostToolUse` text slot. For foreground Bash exits,
`PostToolUseFailure` can replace the diagnostic text while retaining the exit
code in the message and the error flag. Failure withholding and final-result checks use
managed entrypoints. See [SDK deployment](../../../developer-guide/en/aw/deployment/native-sdk.md#configuration-driven-qoder-integration).
