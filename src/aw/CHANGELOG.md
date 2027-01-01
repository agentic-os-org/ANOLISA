# Changelog

[中文版](CHANGELOG_zh.md)

## [0.3.2] - 2026-12-24

### Upgrading from 0.3.1

1. Export audit records you need before restarting AW. The service keeps
   the last 4,096 released audit chains. Run `aw audit-export` regularly.
2. Keep policies and deployment bindings outside reserved service paths.
   Run `aw config validate` to check replacement order. When you compare
   two short policies with `--against`, give the baseline its own binding.
3. Check events with `required: true` in `aw/v1alpha1` policies. AW rejects
   `native_fallback` for these events even if all steps use `best_effort`.
4. In Python, pass ACP permission options as a list. Tuples now raise
   `invalid_acp_permission`.
5. To add mandatory checks to an all-`best_effort` AgentScope or Qoder CLI
   registration, create a new instance. `aw update` rejects this change.

### Added

- `aw config profile` generates a tool profile offline. It imports the
  target module, so use only trusted Python or JavaScript packages.
  `aw instance exec` starts the application with the same PID as AW.
- Qoder can resume a saved session by ID with `--resume ID`. Shared
  Node.js workers can bind tool calls to an admitted session.
- The sec-core Provider can check shell output separately from other
  tool results. Set `pii.min_severity` to `deny` to let warnings pass.
- Local command Hooks can opt in to `reply: decision` to explain a denial.
  Set `include_process_identity: true` to give a Provider verified Agent
  process details.
- Python and Node.js hosts can publish session identities to AgentSight
  v3. QwenPaw can bind tool calls to the original session for one reply.
- The AW RPM build now includes `aw-provider-ws-ckpt`. Automatic
  checkpoints remain opt-in.

### Fixed

- With only `best_effort` hooks, registered AgentScope workers and Qoder
  CLI sessions can continue when the AW service stops. Completed tools
  keep their results and do not run again.
- In Python and TypeScript, `LanguageSource.create()` now allows up to
  5 seconds each for registration and opening a task Scope by default.
  AW discovers Providers during both operations.
- A background connection attempt from `instance.start()` now lets Node.js
  exit when the application has no more work.
- The TypeScript SDK rejects RPC replies that contain invalid UTF-8.
- For protected foreground Bash failures with `on_error: report`, the
  Qoder SDK keeps the exit code and replaces the diagnostic with a notice
  if the check fails or the text is truncated. The session can continue.
- By default, output scans share up to 200 ms per Provider call to wait
  for a missing sec-core daemon socket. The original deadline still
  applies. A lost reply ends the scan without a retry.
- SDK cleanup preserves tool results, exceptions, cancellation and exit
  status. A Pi worker can accept new sessions after a failed session close.
- AW keeps management requests available when slow clients occupy workers.
  A repeated approval cannot resume the same step twice.
- `aw instance setup` reports where to recover displaced settings after
  a failed update. Removal preserves files that another process replaced.

## [0.3.1] - 2026-12-17

### Added

- **AW**: Updated to v0.3.1, add `aw plan --require-complete` offline Hook
  coverage checks, so CI and release pipelines fail fast when a deployment plan
  leaves coverage gaps or skips optional steps
  ([#12557](https://github.com/agentic-os-org/ANOLISA/pull/12557)).
- **AW**: Updated to v0.3.1, propagate scoped tool and session dispatch
  identities across Python and Node.js SDK worker threads, so multi-session SDK
  applications and file-tool workers preserve per-call attribution off the main
  event loop
  ([#12194](https://github.com/agentic-os-org/ANOLISA/pull/12194),
  [#13174](https://github.com/agentic-os-org/ANOLISA/pull/13174),
  [#13175](https://github.com/agentic-os-org/ANOLISA/pull/13175),
  [#13176](https://github.com/agentic-os-org/ANOLISA/pull/13176),
  [#13361](https://github.com/agentic-os-org/ANOLISA/pull/13361),
  [#13362](https://github.com/agentic-os-org/ANOLISA/pull/13362),
  [#13363](https://github.com/agentic-os-org/ANOLISA/pull/13363)).
- **AW**: Updated to v0.3.1, request interactive approval in the `sec-core`
  Provider before applying a Bash sandbox wrapper, so operators can confirm or
  deny wrapped shell commands before execution resumes
  ([#12854](https://github.com/agentic-os-org/ANOLISA/pull/12854)).
- **AW**: Updated to v0.3.1, package the optional `aw-provider-ws-ckpt`
  workspace-snapshot Provider archive and short-policy template, so Qoder
  deployments with the `ws-ckpt` backend installed separately can capture
  automatic workspace snapshots on `input.submit`
  ([#10326](https://github.com/agentic-os-org/ANOLISA/pull/10326)).

### Fixed

- **AW**: Updated to v0.3.1, isolate QwenPaw native tool-permission denials to
  the rejected tool call, so the Agent receives a sanitized tool error and
  continues the active turn and follow-up turns instead of aborting the run
  ([#13641](https://github.com/agentic-os-org/ANOLISA/pull/13641)).
- **AW**: Updated to v0.3.1, re-register Python and TypeScript SDK listeners
  when the Service releases an active registration while prioritizing explicit
  detach requests and ignoring stale poll timeouts from superseded connections,
  so long-lived SDK workers recover in place without interrupting newer turns
  ([#12993](https://github.com/agentic-os-org/ANOLISA/pull/12993)).
- **AW**: Updated to v0.3.1, validate daemon paths, adapter `shell_tools`
  targets, and route effect/`on_error` combinations during configuration checks
  and accept deployment bindings in `aw status` and `aw stop`, preventing
  misconfigured policies and mismatched service control targets
  ([#13356](https://github.com/agentic-os-org/ANOLISA/pull/13356),
  [#13358](https://github.com/agentic-os-org/ANOLISA/pull/13358),
  [#13359](https://github.com/agentic-os-org/ANOLISA/pull/13359),
  [#13429](https://github.com/agentic-os-org/ANOLISA/pull/13429)).
- **AW**: Updated to v0.3.1, preserve Python SDK profile turn and tool
  identities across admission, guard positional-only receiver bindings,
  classify callback input limits, and propagate cancellation during `aclose`,
  preventing lost attribution, invalid callback arguments, and hung shutdowns
  ([#12037](https://github.com/agentic-os-org/ANOLISA/pull/12037),
  [#12725](https://github.com/agentic-os-org/ANOLISA/pull/12725),
  [#13273](https://github.com/agentic-os-org/ANOLISA/pull/13273),
  [#13355](https://github.com/agentic-os-org/ANOLISA/pull/13355),
  [#13360](https://github.com/agentic-os-org/ANOLISA/pull/13360),
  [#13389](https://github.com/agentic-os-org/ANOLISA/pull/13389)).
- **AW**: Updated to v0.3.1, publish startup configuration snapshots
  atomically, return structured errors for malformed request frames, and
  validate keys and nesting depth in the TypeScript SDK `json_string` parser,
  preventing partial snapshot files from blocking retries and rejecting invalid
  protocol payloads cleanly
  ([#10812](https://github.com/agentic-os-org/ANOLISA/pull/10812),
  [#12255](https://github.com/agentic-os-org/ANOLISA/pull/12255),
  [#12723](https://github.com/agentic-os-org/ANOLISA/pull/12723)).

Upgrade `aw`, selected Providers, and application SDK packages together at
`0.3.1`. The Provider runtime protocol stays at `aw-provider/v1alpha2` (when
upgrading directly from `0.2.4`, migrate policies from `aw-provider/v1alpha1`
and regenerate Deployment Descriptors). To roll back, restore the previous
matched package set (regenerating `v1alpha1` Descriptors if returning to
`0.2.4`) and restart the Service and SDK workers.

## [0.3.0] - 2026-12-14

### Changed

- **AW**: Updated to v0.3.0, upgrade the Provider runtime protocol to
  `aw-provider/v1alpha2` and separate the private management socket (`aw.sock`)
  from the hook data socket (`io.sock`) with attested caller and Provider
  identities, so deployments isolate control operations from per-event hook
  traffic across matching `0.3.0` binaries and regenerated Deployment
  Descriptors
  ([#11796](https://github.com/agentic-os-org/ANOLISA/pull/11796)).

### Added

- **AW**: Updated to v0.3.0, compile short `aw/v1alpha2` capability
  policies from Provider-declared `capabilities.json` manifests with `enforce`
  and `best_effort` assurance and support switching `ask.shell_approval`
  between sessions, so operators can enable security checks, output
  compression, or shell approval across frameworks without writing full
  `v1alpha1` event graphs
  ([#12086](https://github.com/agentic-os-org/ANOLISA/pull/12086),
  [#12319](https://github.com/agentic-os-org/ANOLISA/pull/12319)).
- **AW**: Updated to v0.3.0, admit SHA-256-pinned custom Python and Node.js
  function instrumentation profiles (`sdk.profile_files`) and bind Node hook
  sessions from application payload fields, so SDK applications can govern
  exported tool functions and attribute multi-session calls without custom
  adapters
  ([#12162](https://github.com/agentic-os-org/ANOLISA/pull/12162),
  [#12234](https://github.com/agentic-os-org/ANOLISA/pull/12234)).
- **AW**: Updated to v0.3.0, gate explicit `model.before_request` send attempts
  in the Python and TypeScript SDKs with a reference model-allowlist policy, so
  applications can inspect or block outbound model requests before transport
  dispatch
  ([#12327](https://github.com/agentic-os-org/ANOLISA/pull/12327)).
- **AW**: Updated to v0.3.0, expose `compact.before` pre-compaction
  observations across Claude SDK, Qoder CLI, Qoder SDK, Pi, AgentScope,
  OpenClaw, DeepSeek Harness, QwenPaw, Codex, and Hermes, so Providers can
  record context-compaction triggers without blocking or altering transcripts
  ([#11434](https://github.com/agentic-os-org/ANOLISA/pull/11434),
  [#11435](https://github.com/agentic-os-org/ANOLISA/pull/11435),
  [#11436](https://github.com/agentic-os-org/ANOLISA/pull/11436),
  [#11437](https://github.com/agentic-os-org/ANOLISA/pull/11437),
  [#11438](https://github.com/agentic-os-org/ANOLISA/pull/11438),
  [#11439](https://github.com/agentic-os-org/ANOLISA/pull/11439),
  [#11440](https://github.com/agentic-os-org/ANOLISA/pull/11440),
  [#11441](https://github.com/agentic-os-org/ANOLISA/pull/11441),
  [#11442](https://github.com/agentic-os-org/ANOLISA/pull/11442),
  [#11443](https://github.com/agentic-os-org/ANOLISA/pull/11443),
  [#11444](https://github.com/agentic-os-org/ANOLISA/pull/11444)).
- **AW**: Updated to v0.3.0, redact returned foreground `Bash` nonzero-exit
  diagnostics through `PostToolUseFailure` in Qoder SDK and WarmQuery sessions,
  so configured `tool.after` output masking covers failed shell stderr and
  mixed output while preserving `is_error: true` and the exit-code header
  ([#12603](https://github.com/agentic-os-org/ANOLISA/pull/12603)).
- **AW**: Updated to v0.3.0, package `aw` and bundled Provider RPMs with
  release-matched `aw-sdk-candidate/v4` offline SDK receipts and recover
  refused stale `aw.sock` and `io.sock` endpoints under the private service
  lock, so offline package builds verify SDK parity and interrupted services
  restart in place for surviving clients
  ([#12042](https://github.com/agentic-os-org/ANOLISA/pull/12042),
  [#12251](https://github.com/agentic-os-org/ANOLISA/pull/12251)).

### Fixed

- **AW**: Updated to v0.3.0, load the QwenPaw resident plugin once and hold
  reviewed tool streams until background output publication, preserve optional
  `tool.after` delivery on oversized Qoder writes, route Hermes pre-tool checks
  only when selected by policy, and replace mirrored OpenClaw tool outputs,
  preventing duplicate startup loads, raw stream leaks, and unintended
  pre-tool payload limits
  ([#12041](https://github.com/agentic-os-org/ANOLISA/pull/12041),
  [#12238](https://github.com/agentic-os-org/ANOLISA/pull/12238),
  [#12240](https://github.com/agentic-os-org/ANOLISA/pull/12240),
  [#12315](https://github.com/agentic-os-org/ANOLISA/pull/12315)).
- **AW**: Updated to v0.3.0, retry explicit `sec-core` `scan_busy` responses
  within the active scan deadline, classify `event_size_limit` as
  `input_limit` in SDK callback diagnostics, bound final-gate snapshot
  publication retries, and close settled hooks before replying, preventing
  transient burst fallbacks and callback cleanup races
  ([#11841](https://github.com/agentic-os-org/ANOLISA/pull/11841),
  [#12251](https://github.com/agentic-os-org/ANOLISA/pull/12251),
  [#12598](https://github.com/agentic-os-org/ANOLISA/pull/12598)).

## [0.2.4] - 2026-12-08

### Added

- **AW**: Updated to v0.2.4, broker single-use `permission.request` and
  `tool.before` `ask` approvals across Python and TypeScript SDKs, QwenPaw,
  Qoder SDK, Pi, DeepSeek Harness, Codex workers, Hermes, resident Claude SDK,
  OpenClaw Gateway (`@anolisa/aw-sdk-openclaw`, upgrading the release-matched
  candidate bundle to `aw-sdk-candidate/v4` with eight SDK packages), and
  AgentScope (`anolisa-aw-sdk-agentscope`), so operators and applications can
  approve or deny individual tool executions without widening standing
  permissions
  ([#11184](https://github.com/agentic-os-org/ANOLISA/pull/11184),
  [#11202](https://github.com/agentic-os-org/ANOLISA/pull/11202),
  [#11203](https://github.com/agentic-os-org/ANOLISA/pull/11203),
  [#11211](https://github.com/agentic-os-org/ANOLISA/pull/11211),
  [#11213](https://github.com/agentic-os-org/ANOLISA/pull/11213),
  [#11214](https://github.com/agentic-os-org/ANOLISA/pull/11214),
  [#11221](https://github.com/agentic-os-org/ANOLISA/pull/11221),
  [#11224](https://github.com/agentic-os-org/ANOLISA/pull/11224),
  [#11225](https://github.com/agentic-os-org/ANOLISA/pull/11225),
  [#11226](https://github.com/agentic-os-org/ANOLISA/pull/11226)).
- **AW**: Updated to v0.2.4, attach standard DeepSeek Harness `0.2.1-rc.5` ACP
  turns cooperatively by PID and observe acknowledged ACP `1.4.0` `session.end`
  closures so native ACP hosts can connect via `aw connect --sdk-pid`, deliver
  redacted or compressed Bash outputs to follow-up model requests, and audit
  session completion
  ([#11158](https://github.com/agentic-os-org/ANOLISA/pull/11158),
  [#11159](https://github.com/agentic-os-org/ANOLISA/pull/11159)).
- **AW**: Updated to v0.2.4, support release-mapped method fingerprints in
  `mcp.client.python` across PyPI `mcp` `1.26.0`, `1.29.1`, `1.30.0`, and
  `2.3.0` on CPython 3.11 and add opt-in session attribution for custom Python
  and Node.js SDK tools (`aw_sdk.tid_carrier`, `@anolisa/aw-sdk/tid-carrier`)
  so applications pinned to `mcp` 1.x or running custom multi-session tools can
  enforce tool policies and per-session attribution without modifying framework
  code
  ([#11210](https://github.com/agentic-os-org/ANOLISA/pull/11210),
  [#11294](https://github.com/agentic-os-org/ANOLISA/pull/11294)).
- **AW**: Updated to v0.2.4, define `model.before_request`, `compact.before`,
  and `compact.after` metadata gates in `spec.events` and `aw-provider/v1alpha1`
  and emit `config_revision` (plus `candidate_config_revision` and
  `baseline_config_revision` with `--against`) in `aw config validate --json`
  so integrators can validate model-send and compaction policies uniformly and
  pin exact configuration digests before deployment
  ([#11147](https://github.com/agentic-os-org/ANOLISA/pull/11147),
  [#11686](https://github.com/agentic-os-org/ANOLISA/pull/11686)).

### Fixed

- **AW**: Updated to v0.2.4, isolate QwenPaw waiter cancellation after
  completed foreground drain or reply-stream teardown and scope pre-dispatch
  argument checks when only `tool.after` is configured so repeated
  cancellations no longer fence healthy workers from answering subsequent runs
  and application middleware can prepare unselected tool arguments or return a
  single tool error without aborting the reply
  ([#11460](https://github.com/agentic-os-org/ANOLISA/pull/11460)).
- **AW**: Updated to v0.2.4, match tool selectors before copying payloads or
  enforcing event size and observation quotas, contain optional observer or
  native callback faults to the single invocation, and suppress unchecked tool
  outputs on audited post-tool replacement failures across QwenPaw, Qoder SDK,
  Pi, DeepSeek Harness, Codex, and Hermes so unrelated large tool calls proceed
  undisturbed and transient protection or Service faults do not leak raw output
  or poison subsequent sessions
  ([#11489](https://github.com/agentic-os-org/ANOLISA/pull/11489),
  [#11524](https://github.com/agentic-os-org/ANOLISA/pull/11524)).
- **AW**: Updated to v0.2.4, retain unconfirmed SDK child-scope release records
  across transient endpoint checks and `instance_release_timeout`, verify peer
  Service generation before background retries off the `Controller` poll loop,
  and clear cached error frames on closed `Task` instances in Python and
  TypeScript SDKs so long-lived workers converge pending releases safely
  without delaying control polling or retaining historical request frames
  ([#11524](https://github.com/agentic-os-org/ANOLISA/pull/11524),
  [#11794](https://github.com/agentic-os-org/ANOLISA/pull/11794)).
- **AW**: Updated to v0.2.4, deliver `session.start` and `session.end`
  observations on pre-installed Qoder CLI startup hooks, align `session.start`,
  `turn.stop`, and `session.end` boundaries across managed, native, and SDK
  Hermes `0.23.1` Gateways, and unlock resident Claude synchronous streams
  before request drain while isolating blocked pre-tool checks so session
  observers and attached Claude sessions complete reliably
  ([#11212](https://github.com/agentic-os-org/ANOLISA/pull/11212),
  [#11217](https://github.com/agentic-os-org/ANOLISA/pull/11217),
  [#11218](https://github.com/agentic-os-org/ANOLISA/pull/11218),
  [#11417](https://github.com/agentic-os-org/ANOLISA/pull/11417)).

## [0.2.3] - 2026-12-02

### Added

- **AW**: Updated to v0.2.3, add cooperative PID attachment across DeepSeek
  Harness (`@anolisa/aw-sdk-deepseek-harness`, `deepseek-cordis-hooks`),
  application-owned Codex gateway workers (`@anolisa/aw-sdk/codex-worker`,
  `codex-gateway-hooks`), and frozen Hermes Gateways (`aw_hermes`,
  `hermes-installed-sdk`), shipping seven release-matched SDK packages under
  `aw-sdk-candidate/v3` so multi-framework runtimes can start natively before
  `aw connect --sdk-pid`
  ([#10728](https://github.com/agentic-os-org/ANOLISA/pull/10728),
  [#10729](https://github.com/agentic-os-org/ANOLISA/pull/10729),
  [#10730](https://github.com/agentic-os-org/ANOLISA/pull/10730),
  [#10801](https://github.com/agentic-os-org/ANOLISA/pull/10801),
  [#10803](https://github.com/agentic-os-org/ANOLISA/pull/10803),
  [#11102](https://github.com/agentic-os-org/ANOLISA/pull/11102),
  [#11110](https://github.com/agentic-os-org/ANOLISA/pull/11110)).
- **AW**: Updated to v0.2.3, add `sdk.profiles` runtime instrumentation
  (`aw-hook-source/v1`, `application-hooks` descriptors) and built-in
  `mcp.client.python` and `mcp.client.ts` profiles so Python and TypeScript MCP
  clients can rewrite inputs and redact Pydantic or object tool results without
  duplicate checks inside native Agent adapters
  ([#10597](https://github.com/agentic-os-org/ANOLISA/pull/10597),
  [#10784](https://github.com/agentic-os-org/ANOLISA/pull/10784),
  [#10785](https://github.com/agentic-os-org/ANOLISA/pull/10785),
  [#10889](https://github.com/agentic-os-org/ANOLISA/pull/10889),
  [#11079](https://github.com/agentic-os-org/ANOLISA/pull/11079)).
- **AW**: Updated to v0.2.3, unify `session.start` and `session.end` lifecycle
  observations across QwenPaw, Hermes SDK, DeepSeek Cordis, AgentScope, and
  Codex, add `aw update --pid` for per-process live policy updates, render
  16-Hook adapter coverage, gate OpenClaw Gateway `input.submit`, and define
  single-use `permission.request` approval contracts
  ([#10593](https://github.com/agentic-os-org/ANOLISA/pull/10593),
  [#10813](https://github.com/agentic-os-org/ANOLISA/pull/10813),
  [#11013](https://github.com/agentic-os-org/ANOLISA/pull/11013),
  [#11142](https://github.com/agentic-os-org/ANOLISA/pull/11142),
  [#11149](https://github.com/agentic-os-org/ANOLISA/pull/11149),
  [#11150](https://github.com/agentic-os-org/ANOLISA/pull/11150),
  [#11153](https://github.com/agentic-os-org/ANOLISA/pull/11153),
  [#11157](https://github.com/agentic-os-org/ANOLISA/pull/11157)).
- **AW**: Updated to v0.2.3, add `bind_session` in `aw-provider-sec-core` with
  opt-in Python thread attribution (`aw_sdk.tid_carrier`) and QwenPaw governed
  tool and MCP Driver execution-leaf bindings, plus session `event.cwd`
  pre-tool execution handoffs on Pi so security backends can isolate concurrent
  sessions
  ([#10782](https://github.com/agentic-os-org/ANOLISA/pull/10782),
  [#11132](https://github.com/agentic-os-org/ANOLISA/pull/11132),
  [#11223](https://github.com/agentic-os-org/ANOLISA/pull/11223)).
- **AW**: Updated to v0.2.3, add direct resident Claude SDK transport and
  `claude_sdk.allow_plaintext_http_hosts` so attached Claude workers can call
  explicitly authorized internal HTTP model endpoints
  ([#10706](https://github.com/agentic-os-org/ANOLISA/pull/10706),
  [#10834](https://github.com/agentic-os-org/ANOLISA/pull/10834)).

### Fixed

- **AW**: Updated to v0.2.3, redact mirrored `content[0].text` and
  `structuredContent.output` slots together on Pi tool results while stripping
  divergent structured fields when withholding results
  ([#11103](https://github.com/agentic-os-org/ANOLISA/pull/11103)).
- **AW**: Updated to v0.2.3, negotiate Tokenless Protocol v2 capabilities across
  installed binaries and wrapper scripts so native command rewrites and lossless
  output views remain compatible across backend upgrades
  ([#11007](https://github.com/agentic-os-org/ANOLISA/pull/11007)).
- **AW**: Updated to v0.2.3, bypass ambient HTTP proxies for the local Claude
  model relay, handle split SSE frame boundaries, and pass malformed or
  non-object wire tool inputs to native Claude validation without aborting the
  session
  ([#10715](https://github.com/agentic-os-org/ANOLISA/pull/10715),
  [#10760](https://github.com/agentic-os-org/ANOLISA/pull/10760),
  [#10817](https://github.com/agentic-os-org/ANOLISA/pull/10817)).
- **AW**: Updated to v0.2.3, honor `mode: off` during shadow preflight, check
  execute permissions in `PATH` lookup, canonicalize parent directories for
  symlinked Python virtual environments, reject trailing-slash directory config
  paths, and release disconnected RPC reply slots and endpoint locks cleanly
  ([#10652](https://github.com/agentic-os-org/ANOLISA/pull/10652),
  [#10695](https://github.com/agentic-os-org/ANOLISA/pull/10695),
  [#10766](https://github.com/agentic-os-org/ANOLISA/pull/10766),
  [#10842](https://github.com/agentic-os-org/ANOLISA/pull/10842),
  [#11031](https://github.com/agentic-os-org/ANOLISA/pull/11031)).

## [0.2.2] - 2026-11-25

### Added

- **AW**: Updated to v0.2.2, record instance observations, exits, and source
  coverage transitions locally. Hook plans and public execution audit show
  gaps in optional sources such as AgentSight while preserving native dispatch
  ownership ([#10402](https://github.com/agentic-os-org/ANOLISA/pull/10402)).

### Fixed

- **AW**: Updated to v0.2.2, isolate Python preflight probe results in a private
  `0600` FIFO for Claude SDK, AgentScope, QwenPaw, Hermes, and Codex Hook
  manifests. Claude SDK and AgentScope version probes use the same 15-second
  budget. Temporary runtime discovery sets `OTEL_SDK_DISABLED=true` and removes
  standard `opentelemetry/instrumentation/auto_instrumentation` paths from
  `PYTHONPATH`, keeping startup banners and automatic instrumentation from
  interfering with preflight and preserving the application's environment
  ([#10641](https://github.com/agentic-os-org/ANOLISA/pull/10641)).
- **AW**: Updated to v0.2.2, restore public audit projection for Codex
  `tool.after` with explicit structured completion fields or a standard MCP
  `CallToolResult` (omitted `isError` defaults to `success`).
  `aw audit-export read` exports the `ExecutionEvent` with `resultDigest` and
  `resultStatus`, plus its `AuditRecord`. A plain-string Codex Shell
  `tool_response` without an exit code remains `projection_unavailable`
  (`aw.native_metadata_unavailable`), with no inferred `resultStatus: "success"`.
  Native Hook interception and model-visible result replacement for these
  Shell callbacks continue as before
  ([#10610](https://github.com/agentic-os-org/ANOLISA/pull/10610)).

## [0.2.1] - 2026-11-24

### Added

- **AW**: Updated to v0.2.1, support `tool.after` text-slot replacement in public
  Qoder Hooks with exported WarmQuery helpers (`qoderProfile`, `qoderCapabilities`,
  `qoderInstallRoutes`), and add `pii.output_mode: mask` in `aw-provider-sec-core`
  to redact only sensitive spans while keeping surrounding safe text
  ([#10507](https://github.com/agentic-os-org/ANOLISA/pull/10507),
  [#10533](https://github.com/agentic-os-org/ANOLISA/pull/10533)).
- **AW**: Updated to v0.2.1, add `match.agents` target selectors, per-step
  `off`/`shadow`/`enforce` modes, `native:<adapter>:*` tool wildcards, and
  Provider obligation routing so shared policies can scope and stage checks per
  target ([#10520](https://github.com/agentic-os-org/ANOLISA/pull/10520),
  [#10404](https://github.com/agentic-os-org/ANOLISA/pull/10404)).
- **AW**: Updated to v0.2.1, support `replace_input`, `replace_result`,
  `on_error: withhold_result`, and bounded stream buffering in Python and
  TypeScript `LanguageSource`
  ([#10480](https://github.com/agentic-os-org/ANOLISA/pull/10480)).
- **AW**: Updated to v0.2.1, wire `session.start`, `turn.stop`, and `session.end`
  lifecycle Hooks across adapters and SDKs, and accept explicit
  `open_event.result_status` for `aw audit-export`
  ([#10403](https://github.com/agentic-os-org/ANOLISA/pull/10403),
  [#10174](https://github.com/agentic-os-org/ANOLISA/pull/10174)).

### Changed

- **AW**: Updated to v0.2.1, trim standalone plugin bundles from the default
  unified AW build in `scripts/build-all.sh`; selecting a backend alone still
  installs its full standalone bundle
  ([#9736](https://github.com/agentic-os-org/ANOLISA/pull/9736)).

### Fixed

- **AW**: Updated to v0.2.1, defer cold Qoder Query admission when `session.start`
  and `input.submit` are disabled so model requests overlap PID attachment
  ([#10507](https://github.com/agentic-os-org/ANOLISA/pull/10507)).
- **AW**: Updated to v0.2.1, harden SDK runtime stability by draining completed
  Python/TypeScript RPC connections, rejecting late lifecycle replies on closed
  sessions, and extending Claude Python probe timeouts to 15 seconds
  ([#10392](https://github.com/agentic-os-org/ANOLISA/pull/10392),
  [#10474](https://github.com/agentic-os-org/ANOLISA/pull/10474),
  [#10389](https://github.com/agentic-os-org/ANOLISA/pull/10389)).

## [0.2.0] - 2026-11-20

### Added

- **AW**: Updated to v0.2.0, ship Python and TypeScript runtime SDKs with
  optional Claude, QwenPaw, Pi and Qoder adapters, so applications can install the
  integration they use and keep their native startup and configuration
  ([#10211](https://github.com/agentic-os-org/ANOLISA/pull/10211),
  [#10325](https://github.com/agentic-os-org/ANOLISA/pull/10325)).
- **AW**: Updated to v0.2.0, compile target-specific startup hints offline with
  `aw config descriptor`. SDK applications can use one policy configuration for
  multiple targets and validate a matching descriptor before installing callbacks
  ([#10244](https://github.com/agentic-os-org/ANOLISA/pull/10244)).
- **AW**: Updated to v0.2.0, connect application-owned Claude and Pi workers before
  protected work and support background attachment for the pinned Hermes 0.23.1
  Gateway. Resident integrations keep work bound to the active policy until
  callbacks and cleanup drain
  ([#10290](https://github.com/agentic-os-org/ANOLISA/pull/10290),
  [#10304](https://github.com/agentic-os-org/ANOLISA/pull/10304)).
- **AW**: Updated to v0.2.0, add native Codex and DeepSeek Harness profiles and
  admit final result checks on the verified Qoder SDK, Claude SDK, OpenClaw and
  DeepSeek Harness profiles. Exact versions, transports and covered result types
  are listed in the [capability reference](../../docs/user-guide/en/aw/capabilities.md#hook-support-matrix).

### Changed

- **AW**: Updated to v0.2.0, unify live connection, policy updates and service
  control under the commands below. Update scripts that use retired command
  spellings before switching binaries
  ([#10279](https://github.com/agentic-os-org/ANOLISA/pull/10279)).
- **AW**: Updated to v0.2.0, deliver the six SDK artifacts from one revision with
  an `aw-sdk-candidate/v2` receipt. The four adapter packages require the matching
  0.2.0 core SDK. Existing SDK import paths forward to the installed adapter
  ([#10325](https://github.com/agentic-os-org/ANOLISA/pull/10325)).
- **AW**: Updated to v0.2.0, support decision, constrained mutation and lifecycle
  events in the Provider contract. Native execution requires an admitted
  integration for the particular Hook and effect
  ([#10321](https://github.com/agentic-os-org/ANOLISA/pull/10321)).

### Fixed

- **AW**: Updated to v0.2.0, restore checked text replacement for supported
  QwenPaw tool results before stream and model delivery. Required check failures
  withhold the original result
  ([#10201](https://github.com/agentic-os-org/ANOLISA/pull/10201)).
- **AW**: Updated to v0.2.0, correlate Hermes tool output with the originating
  call so the active policy checks the matching result
  ([#10304](https://github.com/agentic-os-org/ANOLISA/pull/10304)).

### Support and deployment

Linux supports [AW-managed launch, prepared native startup, and application-owned SDK integration](../../docs/developer-guide/en/aw/deployment/lifecycle.md).
Consult the [Hook matrix](../../docs/user-guide/en/aw/capabilities.md#hook-support-matrix)
for observation, blocking, checked input replacement, and text result replacement
by Agent and mode. The framework-free `sdk/application` profile supports input and
before-tool observation and blocking, plus after-tool observation. See the
[Skill checks](../../docs/user-guide/en/aw/capabilities.md#skill-checks) and
[MCP and policy updates](../../docs/user-guide/en/aw/capabilities.md#mcp-and-policy-updates)
for supported sources, managed MCP paths and the idle boundary for each mode.

| Previous entrypoint | 0.2.0 entrypoint |
| --- | --- |
| `aw agent connect` or `aw install --config FILE --agent TARGET` | `aw connect --config FILE --agent TARGET` |
| `aw instance attach` | `aw connect` with native `--agent` and `--pid`, or SDK selection |
| `aw instance attach --remove` or `aw instance detach` | `aw disconnect` with the native target and PID, or `--sdk-instance` |
| `aw instance update` | `aw update` |
| `aw serve`, `aw status`, `aw stop` | `aw service serve`, `aw service status`, `aw service stop` |
| `aw validate` | `aw config validate` |

Keep application runtimes and credentials in the native environment. Install the
selected Provider bridges with the matching AW version and provision their
backends separately. Stop affected instances before upgrading, validate the
configuration with the new binary, regenerate any deployment descriptors, and
restart the service and applications through the selected entrypoints. Keep
the previous binary, Provider and SDK packages, configuration and launcher
scripts together for rollback.

## [0.1.1] - 2026-11-12

### Added

- **AW**: Updated to v0.1.1, manage prepared native instances across eight
  Adapters and apply policy updates after their work drains.
- **AW**: Updated to v0.1.1, export bounded public audit and runtime facts so
  applications can inspect instance state and completed work.
- **AW**: Updated to v0.1.1, let supported before-tool Providers replace checked
  tool input before native authorization and execution.
- **AW**: Updated to v0.1.1, let the sec-core Provider wait for its backend
  socket within the check budget during parallel startup
  ([#9881](https://github.com/agentic-os-org/ANOLISA/pull/9881)).

### Changed

- **AW**: Updated to v0.1.1, shorten ordinary QwenPaw startup with private
  Registry registration and recognize generated pip/uv console scripts
  ([#9959](https://github.com/agentic-os-org/ANOLISA/pull/9959)).
- **AW**: Updated to v0.1.1, prepare native startup and idle policy updates for
  Qoder CLI, OpenClaw, Hermes, Pi, Claude SDK and AgentScope integrations.
- **AW**: Updated to v0.1.1, wake shared Service connections when readable to
  reduce control-call latency across Adapters
  ([#9837](https://github.com/agentic-os-org/ANOLISA/pull/9837)).

### Fixed

- **AW**: Updated to v0.1.1, preserve native veto and expired-event failure
  actions, keeping denied or timed-out work from continuing unchecked.
- **AW**: Updated to v0.1.1, allow new-prefix Provider installs alongside
  retained 0.1.0 records in the shared database, preserving the rollback copy
  ([#9763](https://github.com/agentic-os-org/ANOLISA/pull/9763)).

### Support and deployment

Linux supports the eight Adapters in the [Hook matrix](../../docs/user-guide/en/aw/capabilities.md#hook-support-matrix).
Seven support checked `tool.before` input replacement; OpenClaw does not.
`tool.after` replacement remains limited to authorized text slots, and native
permission checks retain precedence. Managed MCP and idle policy update boundaries
vary by Adapter and launch mode; see the [support table](../../docs/user-guide/en/aw/capabilities.md#mcp-and-policy-updates).
Local Skill checks use the supported sec-core Provider paths described in the
[Skill reference](../../docs/user-guide/en/aw/capabilities.md#skill-checks).
Deploy the selected Provider and backend separately, prepare the native startup
route, and enable policies in AW configuration. Preserve the previous 0.1.0
packages and configuration for rollback.

## [0.1.0] - 2026-11-07

### Added

- **AW**: First release v0.1.0, apply one policy configuration across native
  Agent integrations, with shared audit, cancellation and instance cleanup
  ([#9222](https://github.com/agentic-os-org/ANOLISA/pull/9222)).
- **AW**: Connect user submission and tool Hooks to structured Providers, scripts
  and native commands. Submission and before-tool checks can block execution;
  structured after-tool Providers can replace authorized result text.
- **AW**: Provide sec-core and Tokenless bridges as separate packages. sec-core
  checks prompt injection, input/output PII, code and supported local Skills;
  Tokenless compresses tool results and suggests command retries.
- **AW**: Run multiple configured Agents against one local service, stop selected
  instances, and update supported resident policies when their tasks have drained.
- **AW**: Preserve native package ownership through staged Makefile installation
  and provide a local bundle installer for independently packaged Providers.

### Support matrix

Linux is supported. The following matrix describes ordinary launch modes;
restricted reloadable modes have additional admission requirements.

| Adapter | Before-tool observe / block | After-tool observe / text replacement | Submission observe / block |
| --- | --- | --- | --- |
| AgentScope | Supported | Supported | Supported |
| Claude SDK | Supported | Supported | Supported |
| Hermes | Supported | Supported | Supported |
| OpenClaw | Supported | Supported | Unavailable |
| Pi | Supported | Supported | Supported |
| Qoder CLI | Supported | Supported | Supported |
| Qoder SDK | Supported | Supported | Supported |
| QwenPaw | Supported | Supported | Supported |

Submission checks cover the integrated text ingress of each Adapter. Result
replacement updates integrated text slots while preserving native metadata and
failure state. Qoder CLI Post checks cover successful tool calls. Skill checks
cover Qoder SDK, QwenPaw, AgentScope and Hermes local sources, plus Pi skill
submissions. Qoder SDK, QwenPaw and AgentScope support idle policy updates in their
ordinary resident/factory modes.

See the [capability reference](../../docs/user-guide/en/aw/capabilities.md) for
MCP, native configuration, private credentials and mode-specific limits, and the
[native test matrix](tests/native-matrix.json) for reproducible version baselines.

### Deployment

- Configure frameworks, application factories, models and backend services,
  then install Providers and enable policies through configuration.
- Integrate Providers independently through the process protocol.
- Upgrade preview deployments together with their Provider paths and policy
  configuration; retain the previous artifacts and configuration for rollback.
