# AW capability support matrix

[中文版](../../zh/aw/capabilities.md)

Use this page to compare Hook coverage, lifecycle boundaries, Skill checks, managed MCP support, and idle policy updates across all AW Agents and SDK integration modes.
See the [Agent index](../../../developer-guide/en/aw/native-agents.md) for verified framework versions and setup guides.

## Choose an integration mode

- **AW-managed launch** (`aw run --config aw.yaml --agent <target>`): Best for CLI Agents and managed workers. See [Configuration and launch](configuration.md).
- **[Direct launch](cli-reference.md#aw-instance-exec)** (`aw instance exec`) lets a service manager supervise the Python or Node.js application at the original PID. The SDK profile connects automatically.
- **Cooperative PID attach** (`aw connect --config aw.yaml --sdk-pid <PID>`): Best for resident Claude, Pi, Qoder, and QwenPaw workers that own startup. See [Cooperative attach/detach](../../../developer-guide/en/aw/deployment/native-sdk.md#cooperative-attach-and-detach), [Claude worker](../../../developer-guide/en/aw/agents/claude-sdk.md), and [Pi worker](../../../developer-guide/en/aw/deployment/native-sdk.md#pi-worker-integration).
- **Framework-free SDK (`sdk/application`)** (`LanguageSource` / `SourceSession` in Python or TypeScript): Best for custom Python or Node.js Agents needing input, tool, lifecycle, or model-send checks. See [Framework-free integration](../../../developer-guide/en/aw/deployment/native-sdk.md#framework-free-integration) and [Model send checks](../../../developer-guide/en/aw/deployment/native-sdk.md#check-each-model-send).
- **Declarative Python profile (`aw_sdk.profile_source`)** (`ProfileSource.probe()` -> `install()` -> `verify()` -> `activate()`): Best for Python apps declaring call sites for `session.start`, `input.submit`, `tool.before`, `tool.after`, `turn.stop`, and `session.end`. See [Python SDK](../../../developer-guide/en/aw/deployment/python-sdk.md).

Key integration contracts:

- **Application-owned QwenPaw Apps and Qoder Queries**: Use the [Python SDK](../../../developer-guide/en/aw/deployment/python-sdk.md) or [TypeScript SDK](../../../developer-guide/en/aw/deployment/native-sdk.md) with explicit native fallback where supported; public-Hook coverage is tracked separately from `aw run`.
- **Resident Claude and Pi SDK attach listeners**: Always require AW before protected work starts and cover configured `input.submit`, `tool.before` (including `replace_input`), and `tool.after` (including `replace_result`). Pi strict result protection covers releases `0.84.2`–`1.5.2`.
- **Resident cleanup**: Pi retires a failed session and accepts a new session on the same worker. If the Claude CLI or callbacks cannot drain, cooperative attach closes only the affected client and reports the error. Under `aw run`, only undrained native work can trigger group termination during disconnect. After native work drains, AW reports unconfirmed cleanup separately and preserves the native result.
- **`sdk/application` and `ProfileSource` data rules**: Strict streaming replacement or withholding requires bounded buffering. For `ProfileSource`, bind each request with `async with profile.request()` (or pass an existing SDK session); use iterator call shapes for lazy results; pass tool inputs as a JSON object or JSON string; writable paths traverse built-in dicts, lists, and tuples while stored attributes remain read-only. For `model.before_request`, applications must honor `block` before every send, including retries.

## Hook support matrix

✓ Declared with contract coverage; × unsupported. Most Adapters replace authorized text slots while keeping native envelopes and failure status. Codex uses the narrower model-text contract noted below.

<!-- aw-regression-matrix:start -->
| Agent | `tool.before` / `observe` | `tool.before` / `block` | `tool.before` / `replace_input` | `tool.after` / `observe` | `tool.after` / `replace_result` | `compact.before` / `observe` | `input.submit` / `observe` | `input.submit` / `block` | `model.before_request` / `observe` | `model.before_request` / `block` | `security.violation` / `observe` | `security.violation` / `block` | `session.end` / `observe` | `session.start` / `observe` | `turn.stop` / `observe` | `turn.stop` / `block` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `agentscope` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | ✓ | ✓ | × |
| `claude-sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | ✓ |
| `codex` | ✓ | ✓ | × | ✓ | ✓ | × | ✓ | ✓ | × | × | × | × | × | ✓ | ✓ | × |
| `deepseek-harness` | ✓ | ✓ | × | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | ✓ | ✓ | × | ✓ | ✓ | × |
| `hermes` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `openclaw` | ✓ | ✓ | × | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `pi` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | ✓ | × |
| `qoder` | ✓ | ✓ | ✓ | ✓ | ✓ | × | ✓ | ✓ | × | × | × | × | ✓ | ✓ | × | × |
| `qoder-sdk` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | × | ✓ | ✓ | × | × |
| `qwenpaw` | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | ✓ | × | × | × | ✓ | ✓ | × |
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

General Hook rules:

- `tool.before` supports `observe` or `block`; `tool.after` supports `observe` or `replace_result` through a structured Provider. Boolean scripts and raw commands cannot replace results.
- Steps can filter tools via [tool selectors](configuration.md#select-tools-for-a-hook-step); native permissions and denials keep precedence.
- Qoder CLI sends failed tool calls to `tool.after` for [audit](../../../developer-guide/en/aw/agents/qoder.md). The Bash failure replacement described below requires Qoder SDK.

Adapter-specific Hook notes:

- **`model.before_request`** checks the selected model and the SHA-256 digest of each buffered JSON send. The [AgentScope 2.0.6 factory](../../../developer-guide/en/aw/agents/agentscope.md#check-chat-completions-before-sending) and [QwenPaw 2.2.2.post1 resident App](../../../developer-guide/en/aw/agents/qwenpaw.md#check-model-requests) cover main Chat Completions replies, retries and fallback. To enable this Hook at launch or during an idle update, AgentScope workers need the client versions listed in the factory guide. Direct calls and background summaries are outside this scope. The [controlled Codex Responses gateway](../../../developer-guide/en/aw/agents/codex.md#check-responses-before-dispatch) requires an application-owned SDK session. The Codex CLI row excludes this optional gateway.
- **Codex (`0.163.0`, `0.166.0`)**: Verified for ordinary model-visible text replacement via `PostToolUse` when Code Mode is disabled, no peer `PostToolUse` Hooks exist, and (`0.166.0`) a static direct-tool model catalog is configured. Prior capture, telemetry, and Hook failures are outside this scope. Required `tool.before` rejects peer `PreToolUse` Hooks (which could rewrite arguments after AW checks them). Local `app-server` stdio keeps the same effects when thread/turn `cwd` and config stay unchanged; `0.166.0` gateway enforces fresh fixed-cwd threads, adds a separate model-egress credential check, and supports [late worker attachment](../../../developer-guide/en/aw/agents/codex.md#attach-after-app-server-initialization). Shell and MCP notifications can still carry raw output. See the [Codex guide](../../../developer-guide/en/aw/agents/codex.md).
- **`input.submit` across Adapters**: Supported for `observe` and `block` before model dispatch in ordinary resident Qoder SDK and QwenPaw, Claude SDK foreground/resident factories, Pi workers, AgentScope 2.0.6 (`reply` / `reply_stream`; see [input contract](../../../developer-guide/en/aw/agents/agentscope.md#check-user-input-before-a-reply)), DeepSeek Harness headless turns, and local Codex CLI headless turns. Claude accepts strings or one async text message and closes rejected/cancelled inputs before reuse. Pi requires `runWorker` and literal interactive text (rejecting media, `input`/`context`/`before_provider_request` handlers, expanded slash commands, queued ingress, and direct user/request rewrites). DeepSeek rejects non-text submissions when enabled (Web/SDK/ACP paths await native acceptance). Restricted reloadable modes and unsupported Adapters reject `input.submit`. See [submission checks](security.md#check-user-submissions).
- **Tool PII (`Qoder SDK` / `QwenPaw`)**: Verified on Qoder SDK `1.0.56` / Worker `1.1.78` ordinary resident Queries and QwenPaw `2.2.2.post1` / AgentScope `2.0.10` App replies. Input checks run before dispatch; output checks replace one authorized text slot and withhold delivery on required failure. QwenPaw buffers selected tool streams before SSE/model delivery. Qoder SDK `--reloadable` rejects result replacement. Multi-block/media, managed MCP, and background PII require separate acceptance. See [PII setup](security.md#check-tool-pii-with-qoder-sdk-or-qwenpaw) and [native cases](../../../../contribute/en/aw/testing.md#tool-pii-acceptance).
- **Qoder SDK `Read`, foreground Bash failures, and final result gate**: Foreground `Read` text results support PII replacement while preserving metadata (images/non-text require separate acceptance). On [foreground Bash failures](../../../developer-guide/en/aw/deployment/native-sdk.md#configuration-driven-qoder-integration), the Worker clips diagnostics over 10,000 UTF-16 code units (including the exit header), which fails replacement (`best_effort` may deliver the original text). With `on_error: report`, a protected result keeps the exit code and a fixed notice after truncation or a recoverable Provider fault. The Query can continue. Qoder SDK `1.0.57` / Worker `1.1.81` also provides a required [final result gate](../../../developer-guide/en/aw/agents/qoder-sdk.md#final-tool-result-gate) for single foreground Bash Queries on Linux `arm64`/`x64`.

### 16-Hook coverage by Agent

Legend: `o` observe, `b` block, `ri` replace_input, `rr` replace_result, `a` ask, `×` unsupported.

Generated from [tests/regression-matrix.json](../../../../src/aw/tests/regression-matrix.json). Shows declared default profiles (conditional approval profiles appear above). AW Service and AgentSight emit `runtime.observed`, `runtime.exited`, and `coverage.changed`.

<!-- aw-hook-coverage:start -->
| Agent | `session.start` | `input.submit` | `tool.before` | `tool.after` | `permission.request` | `compact.before` | `compact.after` | `subagent.start` | `subagent.stop` | `turn.stop` | `session.end` | `model.before_request` | `security.violation` |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `agentscope` | o | o b | o b ri | o rr | × | o | × | × | × | o | × | o b | × |
| `claude-sdk` | o | o b | o b ri | o rr | × | o | × | × | × | o b | o | × | × |
| `codex` | o | o b | o b | o rr | × | × | × | × | × | o | × | × | × |
| `deepseek-harness` | o | o b | o b | o rr | × | o | × | × | × | o | × | × | o b |
| `hermes` | o | o b | o b ri | o rr | × | o | × | × | × | o | o | × | × |
| `openclaw` | o | o b | o b | o rr | × | o | × | × | × | o | o | × | × |
| `pi` | o | o b | o b ri | o rr | × | o | × | × | × | o | o | × | × |
| `qoder` | o | o b | o b ri | o rr | × | × | × | × | × | × | o | × | × |
| `qoder-sdk` | o | o b | o b ri | o rr | × | o | × | × | × | × | o | × | × |
| `qwenpaw` | o | o b | o b ri | o rr | × | o | × | × | × | o | × | o b | × |
| `sdk` | o | o b | o b ri | o rr | × | o | × | × | × | o b | o | o b | × |
<!-- aw-hook-coverage:end -->

## Lifecycle boundaries

Session Hooks observe native lifecycle events, and `turn.stop` either observes a completed turn or checks an attempted stop before finalization.
AW records the native stop/end reason alongside session, turn, task, and process identities, keeping policy step outcomes separate from native results.

| Entry | Lifecycle boundary |
| --- | --- |
| Qoder CLI | Managed TUI (`1.1.64`, `1.1.91`) with fixed policy observes `compact.before`. Ordinary launches and `aw instance setup` hooks deliver native `SessionStart` and `SessionEnd` (restart older AW services before launching Qoder). The pinned `Stop` payload lacks a turn ID. `--reloadable` and TUI attach use these boundaries for readiness and cleanup. |
| Qoder SDK | Ordinary managed Queries observe session start and end. The public-Hook bridge observes session start. Restricted reloadable and final-result profiles exclude these routes. |
| Claude SDK | Python foreground/resident factories check native `Stop`; a `block` asks Claude to continue with the Provider's reason. SDK `init` and confirmed disconnect supply session boundaries. Duplicate `Stop` deliveries with the same control request ID reuse the decision; a new request ID reruns policy. |
| QwenPaw and AgentScope | Ordinary replies observe `ReplyEndEvent` (including interruption and iteration limits), keeping native reply IDs on resume. Both observe the first admitted `on_reply` per native session ID. |
| Hermes | Managed chat, dedicated native Gateways, and SDK Gateways observe `session.start` (`on_session_start`), `turn.stop` (`on_session_end` with turn ID), and `session.end` (`on_session_finalize`). Dedicated native Gateways select lifecycle events at startup and allow idle observer updates. Reloadable local chat keeps tool/input boundaries. SDK session-start requires `plugins.hook_callback_timeout: 0`. |
| Pi | Factory creation/disposal reports sessions; native `turn_end` reports the model stop reason (including errors and cancellation). |
| OpenClaw | Verified ordinary Gateway reports native session start/end; initial `before_agent_finalize` observes stop requests with a turn or run ID. |
| Codex | Managed `exec` and local stdio `app-server` (`0.163.0`, `0.166.0`) observe `compact.before`. Trusted commands observe `SessionStart` and initial `Stop`; `exec --ephemeral` observes `SessionEnd` (set `session.end.budget_ms` to `1`–`1000` ms for Codex's 3-second shutdown limit). Run `aw connect` after enabling events and review native Hook definitions. |
| DeepSeek Harness | Cordis SDK Bridge observes the first admitted Task per session ID. Managed launches observe Agent creation and committed `turn/end`. The pinned headless runtime emits no session-end receipt on exit. |

### Observing a host-owned session close

`session.end` records that a host closed an active session (`effects: [observe]`, `on_error: report`).
Pass the known close reason (or `unknown` if unavailable). A failed observation is reported after close; never retry the close action itself, because retries can hit a newly resumed session.

| Coverage across the 10 built-in frameworks | Verified scope |
| --- | --- |
| Default Adapters | 6 support `session.end / observe`: Claude SDK, Hermes, OpenClaw, Pi, Qoder CLI, and Qoder SDK. |
| With verified host integration | Count each framework once. A host owning a close transition may report it through `sdk/application`; standalone SDK tests do not increase the framework count. |

Call `SourceSession.sessionEnd` (TypeScript) or `session_end` (Python) after the host's close transition succeeds and before releasing the AW Scope.
If a host can resume a session ID, assign a fresh `sessionEpoch` / `session_epoch` at each activation and reuse it for start, close, and redelivery within that Scope (requires an AW Service supporting epochs). Duplicate close calls never run the Provider twice.
For AgentScope and QwenPaw, the host must own an explicit close transition (reply completion, object disposal, or chat-map deletion is insufficient). Verify first close, duplicate delivery, and second close after resume.

## 16 common Hooks

Public Provider Hook status (see the matrix above for per-Adapter effects):

| Hook | Status |
| --- | --- |
| `session.start` | Observe in the lifecycle entries above |
| `input.submit` | Observe and block across all 10 Adapters on documented text entrypoints (OpenClaw requires verified `2026.9.6` foreground Gateway) |
| `tool.before` | Implemented |
| `tool.after` | Implemented |
| `permission.request` | Available on the conditional approval profiles listed above |
| `compact.before` | SDK can observe pre-compaction attempts; see matrix for native coverage |
| `compact.after` | Metadata contract defined; awaiting native profile verification |
| `subagent.start` | Planned |
| `subagent.stop` | Planned |
| `turn.stop` | Observe in lifecycle entries above; block in Claude Python and explicit SDK integration |
| `session.end` | Observe in lifecycle entries above |
| `model.before_request` | `observe` and `block` for the AgentScope and QwenPaw entries above and explicit `sdk/application` senders |
| `runtime.observed` | Planned |
| `runtime.exited` | Planned |
| `security.violation` | Implemented for pinned DeepSeek Harness `0.2.1-rc.5`; experimental for verified OpenClaw `2026.9.5`–`2026.9.7` Gateway with explicit OpenAI-completions (`observe` and `block`) |
| `coverage.changed` | Planned |

Final `security.violation` boundaries:

- **Claude SDK**: Admitted conditionally for exact Python/TypeScript SDK + bundled CLI builds; checks serialized Anthropic tool results after Post callbacks and fails closed on unknown builds. See [Claude final-result limits](../../../developer-guide/en/aw/agents/claude-sdk.md#final-tool-result-security-boundary).
- **OpenClaw**: Requires an exact build and a foreground, non-reloadable Gateway; inspects model requests after native transforms and fails closed on unknown builds or paths. See [OpenClaw final-result checks](../../../developer-guide/en/aw/agents/openclaw.md#final-tool-result-checks).
- **Qoder SDK**: `1.0.55`/`1.0.56` keep ordinary Hook coverage only; verified `1.0.57` / Worker `1.1.81` foreground legacy profile provides final checking on Linux `arm64`/`x64`.

## Skill checks

| Agent | Trigger | Notes and reference |
| --- | --- | --- |
| Qoder SDK (`1.0.56` / Worker `1.1.78`), QwenPaw (`2.2.2.post1` / AgentScope `2.0.10`) | `tool.before` (`check_skill`, ordinary resident mode) | Refusal stops instructions before model delivery; `--reloadable` and interactive `ask` unsupported. Registered as `skill-ledger` (`skill-objects` on QwenPaw) in [native-matrix.json](../../../../src/aw/tests/native-matrix.json). See [Skill setup](security.md#check-skills-before-loading). |
| AgentScope (`2.0.6`) | `tool.before` (`check_skill`) | Reuses Toolkit resolver; covered by `skill-objects` and `skill-provider` suites. |
| Hermes (local chat) | `tool.before` (`skill_view`) | Directory-based `skill_view` check. See [Hermes Skill trust](../../../developer-guide/en/aw/agents/hermes.md#skill-trust). |
| Pi (`0.84.2`–`1.5.2`) | `input.submit` (`/skill:name`) | Pins directory content before Ledger validation; prompt/PII checks inspect expanded text (`skill-objects`, `skill-input`). See [Pi Skill validation](../../../developer-guide/en/aw/agents/pi.md#validate-skill-submissions). |

## Task-private credentials

AgentScope SDK `2.0.6` factory replies support application-owned private credential leases.
Tools consume their private execution environment while public Hooks and model results see redacted values. Lease acquisition, tool drain, and revocation keep policy updates `busy`.
Registered as `private-lease` and `private-native` in [native-matrix.json](../../../../src/aw/tests/native-matrix.json). See [Task-private tool credentials](../../../developer-guide/en/aw/agents/agentscope.md#task-private-tool-credentials).

## MCP and policy updates

Python and Node.js applications can apply AW policies to existing MCP clients via a startup builtin profile: `tool.before` can block or rewrite server arguments; `tool.after` can redact `content[0].text` and withhold results on Provider failure (other content blocks and structured results need separate boundaries). See [Builtin instrumentation profiles](../../../developer-guide/en/aw/deployment/native-sdk.md#builtin-instrumentation-profiles).

| Entrypoint | Managed MCP | Idle policy updates |
| --- | --- | --- |
| Qoder SDK | AW binds each in-process or remote MCP call to one Query. [`createQoderRemoteMcpServer`](../../../developer-guide/en/aw/agents/qoder-sdk.md#remote-mcp-clients) requires an ordinary or prepared resident Query factory. The `--reloadable`, public-Hook and final-result profiles do not support it. | Ordinary or prepared native factory; all Queries must close |
| QwenPaw App | Explicitly wrapped MCP client calls | Ordinary or prepared native App; all replies and cleanup must drain |
| AgentScope SDK | Exposed native tool callbacks | Ordinary or prepared native factory; reply, tool, and Scope cleanup must finish |
| Claude SDK resident | In-process handlers; single-text compression (`report` faults keep original) | Prepared native factory; all clients must disconnect and finish cleanup |
| Pi SDK | MCP clients exposed as managed custom tools | Prepared native worker factory; all sessions must close |
| OpenClaw Gateway | Exposed native tool callbacks | Prepared native Gateway; successful run and drained tool callbacks |
| Hermes local chat | Exposed native tool callbacks | Prepared native chat; completed turn and drained callbacks |
| [Hermes Gateway](../../../developer-guide/en/aw/agents/hermes.md#run-a-native-gateway-with-background-attachment) | Native in-process tool callbacks | After protected turns and workspace bindings drain |
| Qoder CLI | Exposed native tool callbacks | Prepared native TUI/print (TUI also supports pre-request attach or `--reloadable`); requests and cleanup must finish |

Policy update prerequisites:

- Prepared native entrypoints load the default `aw.yaml` with `aw update --agent TARGET` once active work drains.
- SDK apps keep their AW factories; OpenClaw, Hermes, and QwenPaw require one-time startup preparation and restart; Qoder TUI attaches before the first request. Unprepared processes have no ready AW instance.
- Ordinary `aw run` for Pi, Claude SDK, OpenClaw, and Hermes still requires a restart. Qoder SDK and QwenPaw keep restricted `--reloadable` modes (QwenPaw also keeps restricted external attachment). See [Policy updates](../../../developer-guide/en/aw/deployment/policy-updates.md).
- Configure MCP checks for real input semantics: [Qoder SDK / QwenPaw MCP](../../../../src/aw/docs/design/en/adapters/structured-mcp.md) · [Claude SDK MCP](../../../../src/aw/docs/design/en/adapters/claude-mcp.md).
- Qoder SDK also supports [pinned Bash credential consumers](../../../developer-guide/en/aw/agents/qoder-sdk.md#native-bash-command-consumers) and [native configuration with prewarming](../../../developer-guide/en/aw/agents/qoder-sdk.md#native-configuration) (note that later native rewrites fall outside public-Hook input guarantees).

## Boundaries

- **DeepSeek Harness `0.2.1-rc.5`**: Masks both foreground Bash stdout copies and withholds the entire result on a strict output fault before observers and model delivery. [DeepSeek Harness](../../../developer-guide/en/aw/agents/deepseek-harness.md)
- **Hermes `0.23.1`**: Supports `tool.after` with `on_error: withhold_result`, replacing failed results with `AW result withheld` before tool history. Earlier tool side effects persist.
- **Ordinary Qoder SDK and QwenPaw**: Accept `on_error: withhold_result` on `tool.after`, withholding delivery and stopping later dispatch. Earlier side effects remain.
- **AgentScope `2.0.6+`**: Accepts `withhold_result` on `tool.after` (when bridge replacement is supported), replacing unchecked results with an error placeholder at the end of the middleware chain.
- **Pi managed `tool.after`**: `on_error: report` keeps the checked original result on Provider/transport faults and allows the next prompt. Pre-tool faults, `block`/`withhold_result` post faults, cancellation, identity, and cleanup errors stop the task. Input rejections allow another prompt after cleanup.
- **Claude SDK resident `tool.after`**: `on_error: report` keeps the original result for audited recoverable Provider faults (including HTTP MCP text/`structuredContent` and built-in tools like Bash) and lets the client accept another task after callbacks drain. Unconfirmed pre-tool checks deny the call; managed SDK MCP converts invalid handler outputs to tool errors before `tool.after`; identity, cancellation, cleanup, audit, or `on_error: block` failures remain fail-stop. See [Resident deployment](../../../developer-guide/en/aw/deployment/resident.md).
- **QwenPaw configuration-driven SDK plugin**: Admits at first reply (session observer), input submission (input checks), or first tool (tool-only policies, letting model inference overlap attachment before fixing Scope). Pinned suites cover after-only, before-only, and input-only configs on QwenPaw `2.2.2.post1` / AgentScope `2.0.10`. `AfterOnlyPlugin` keeps its narrower contract. See [Python SDK deployment](../../../developer-guide/en/aw/deployment/python-sdk.md#install-and-integrate).
- **Qoder SDK configuration-driven bridge (`qoder-public-hooks`)**: Uses public native Hooks and cooperative PID attach. When `session.start` and `input.submit` are disabled, model inference can start before attach and first-tool admission fixes Scope. Supports input/tool-before observe/block, `PostToolUse` text replacement, and `PostToolUseFailure` diagnostic replacement (keeping exit code and error flag). Failure withholding and final-result checks require managed entrypoints. See [SDK deployment](../../../developer-guide/en/aw/deployment/native-sdk.md#configuration-driven-qoder-integration).
- **OS isolation**: AW enforces policy through native Hooks; deploy OS sandboxes separately.

The matrices are generated from [regression-matrix.json](../../../../src/aw/tests/regression-matrix.json); pinned baselines live in [native-matrix.json](../../../../src/aw/tests/native-matrix.json) (see [Contributing](../../../../src/aw/CONTRIBUTING.md)). Recorded baselines identify reproducible inputs; other releases can use the same native contracts.

## Native configuration loading

The shared native-loader API and offline source-reference editor keep original files untouched and separate declaration, load, admission, and activation.
Built-in Adapter source selection rules stay documented in each Agent guide. See [Record native configuration sources](configuration.md#record-native-configuration-sources).

### Claude SDK native configuration

| Native capability | Compatibility | AW boundary |
| --- | --- | --- |
| Default discovery, user/project/local sources, inline/file settings | Preserved via SDK loader | Original files and precedence remain native |
| Resident model endpoint in native settings | Anthropic Messages upstream follows effective settings | Confirmed session route sends model responses through AW before accepting queries |
| Project Skills and local plugins | Preserved; CLI discovery verified | Internal commands need separate coverage evidence |
| CLI settings/project/plugin argument rewrites | Available on ungoverned tools | Enforced pre-tool checks deny guarded tools that also have matching settings hooks; separate plugin hooks keep public-Hook coverage |
| SDK, HTTP, and stdio MCP configuration | Preserved without protocol conversion (HTTP tenant headers tested) | Native callbacks support observe/before policies; HTTP MCP `tool.after` compresses model-visible strings (`structuredContent` or single text block); `report` faults keep the original |

On verified SDK `0.2.88` / CLI `2.1.161`, native `disableAllHooks: true` disables settings Hooks while SDK-registered AW callbacks continue running; with output-only policies, settings hooks may still rewrite tool inputs. See the [Claude SDK guide](../../../developer-guide/en/aw/agents/claude-sdk.md) for runtime and callback composition limits.
