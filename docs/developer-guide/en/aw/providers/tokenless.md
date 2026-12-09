# Tokenless Provider integration reference

[中文版](../../../zh/aw/providers/tokenless.md)

This reference is for integration and maintenance. For installation and daily use,
see the [user guide](../../../../user-guide/en/aw/tokenless.md).

The optional Tokenless Provider replaces a completed tool's model-visible text
with compression selected under Tokenless's configured reversibility policy. AW
checks replacement bounds; it does not independently prove semantic losslessness.
Qoder CLI/SDK, OpenClaw, QwenPaw, Hermes, Pi, AgentScope SDK 2.0.6 and Claude SDK native Bash use the same Provider protocol for PreTool command optimization and PostTool
compression. Schema compression and authorized retrieval remain separate.

## Install and enable

Use the [AW delivery archives](../../../../user-guide/en/aw/installation.md).
The Provider archive contains the bridge, examples and template only.
Install the Tokenless backend CLI separately through the backend owner. The CLI
links RTK v0.49.0 with Tokenless's statistics, pytest and library patches, so no
separate `rtk` executable is needed. The Provider prefix does not contain backend
executables or RTK source/provenance receipts.

Retry suggestions launch the configured CLI by absolute path as `tokenless rtk`;
AW discovers no RTK from PATH or HOME. The Provider treats a command's output as
RTK-owned only when the command launches the configured path, the file it resolves
to, or an executable named `tokenless`. When the configured path is a script that
starts the CLI, the CLI's file must be named `tokenless`.

Install the AW CLI through its ordinary Makefile and optional Provider bridge
through the Provider API into a separate extension prefix. Initialize with the
explicit Tokenless template and `PROVIDERS_DIR` and `TOKENLESS_CLI` values.
The combined template additionally requires `SEC_CORE_CLI` and `SOCKET`.
Templates contain no package requirements; a native Provider prefix works without
AW records. See the [complete user commands](../../../../user-guide/en/aw/tokenless.md).
Installing files does not enable the Provider.

For supported targets, copy the
[shared example](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml),
replace its executable paths, and keep both state directories outside the
immutable installation prefix. Use the framework-specific profile and launch flags from the
[AW guide](../validation.md).

Pi uses the SDK application factory described in the [Pi launch guide](../agents/pi.md);
the package configuration generator still targets Qoder/OpenClaw.

For AgentScope SDK, wire every public factory through `AwBridge`; the
[SDK lifecycle example](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml)
combines sec-core checks/observation with both Tokenless operations. Follow the
[SDK launch contract](../agents/agentscope.md) for Python and factory setup.

The private configuration requires `version: 1`. Short-policy compression sets
`best_effort: true` so CLI failures during `post_tool` preserve the original output.
The default is `false`, which reports these failures to AW. Deploy a matching
Provider with the short-policy compiler. Earlier Provider builds reject the new
configuration field during validation. Its fixed argv is
`aw-provider-tokenless --cli ABS_FILE --data-dir ABS_DIR`. Configurations generated
from earlier templates may append `--rtk ABS_FILE --rtk-sha256 HEX`; the Provider still
accepts that pair but no longer reads or executes it, because the CLI rewrites to
itself. The view command rejects the pair.
The bridge calls `tokenless compress` using Protocol v2 and sets
`TOKENLESS_DATA_DIR` for that child.
CLI statistics use the Agent, session and tool-call identifiers supplied by AW.
The CLI's statistics measure selected compression, not verified native adoption.

PreTool first advertises lossless PostTool replacement. If the CLI rejects the
request schema (exit 2), the bridge retries with the baseline rewrite
capabilities within the same deadline. When `--cli` points to an ELF binary, directly or through a
symlink, the bridge caches a successful fallback in a writable `--data-dir`.
Replacing the binary or switching the symlink target triggers negotiation on
the next call. A launch script can switch backends independently, so the bridge
negotiates on every call through a script.

AW Journal stores metadata; Tokenless can independently retain complete compressed text. See [data and privacy](../../../../user-guide/en/aw/tokenless.md#data-and-privacy) for recording switches and locations.

## PreTool and permission behavior

The Qoder route in the source templates and shared example uses `tool.before` → `pre_tool` with
`effects: [replace_input]` and `on_error: block`. This requires a build with input
replacement support; released AW 0.1.0 supports the legacy `effects: [block]`
retry mode. Supported shell tools are `Bash`, `exec`, `terminal`, `shell`,
`run_shell_command` and `execute_shell_command` (case insensitive), with a
nonempty string `command`. Other inputs pass through without calling the CLI.

Input replacement uses Tokenless Protocol v2 `replace_arguments`. AW retains the
call identity, asks every subsequent before step to check the candidate, and
returns revised arguments only after the last check succeeds. Configure the
rewrite as the first applicable before step, with `[replace_input]` as its only
effect, and use `on_error: block` on every before step. Put sec-core scans after
the rewrite. Qoder CLI/SDK, Claude SDK, QwenPaw, Hermes, Pi and AgentScope adopt
checked arguments in the same invocation. Native permission checks still apply;
the rewrite grants no approval. Non-command arguments remain unchanged.

OpenClaw 2026.9.6 can retain arguments from an earlier plugin approval and
ignore a later checked replacement. Its Adapter therefore rejects
`replace_input`. In a shared Qoder/OpenClaw configuration, `tokenless.json` and
`sec-core-tokenless.json` select a separate block-and-retry step for OpenClaw;
the combined template scans the original command first. The OpenClaw-only
templates retain block-and-retry for both targets when used together.

Existing `[block]` configurations retain their retry suggestion behavior and
`on_error` policy. They do not acquire input replacement automatically.

The Tokenless integration recognizes a standalone attributed RTK wrapper in executed
arguments, in which an absolute `tokenless` executable runs its `rtk` subcommand,
and supplies `output_optimization: rtk` to PostTool. The retry's call ID may
differ from the blocked attempt. Quoted or escaped argument literals and symlinked
state directories preserve this ownership. Supported execution prefixes are literal
environment assignments, `env NAME=value ...`, bare `sudo`, `noglob`, `command`,
`exec`, and `shadowenv exec --`; these forms may be combined. Other wrapper forms
(including extra flags), bare RTK commands, foreign attribution and compound shell
commands are not inferred as RTK-owned. Input-replacement errors, invalid responses and timeouts block the pending call.
Legacy retry mode retains its configured failure action. To use Tokenless PostTool
without its PreTool, remove these steps from `events.tool.before.steps` in the
template JSON, or `spec.events.tool.before.steps` in the generated AW configuration:

| Template | Remove step IDs |
| --- | --- |
| `tokenless.json` | `rewrite-command`, `retry-command-openclaw` |
| `tokenless-openclaw.json` | `rewrite-command` |
| `sec-core-tokenless.json` | `rewrite-command`, `retry-command-openclaw` |
| `sec-core-tokenless-openclaw.json` | `rewrite-command` |

For either combined template, keep `tool.before` enabled and required with its
`scan-code` step and `on_error: block`. Remove the now-empty `tool.before` event
only from the Tokenless-only templates. Retain the Tokenless Provider and
`tool.after`'s `compress-result` step in all templates; combined templates also
retain `observe-completion`.

Recovery remains `none` in this delivery. Recovery entry points, Stash, retrieval
scope and retrieval-output bypass belong to the Tokenless integration layer; enabling
PreTool does not provide those capabilities or Schema compression. Recognized raw
pnpm output can still use `build_log_reduction` for notification, dependency-list and
decorative-bar layout compaction with semantic `lossless` recoverability and no Stash
writes. That same label also covers progress omissions, which report `retrievable`
and require an available recovery path; recovery `none` excludes them. This does not
change PreTool ownership of `pnpm install` or RTK-output bypass rules. See [pnpm boundaries](../../../../user-guide/en/tokenless/index.md#pnpm-install-output).

## Result and failure behavior

| Framework | Model-visible replacement entry |
| --- | --- |
| Qoder | `PostToolUse` → `hookSpecificOutput.updatedToolOutput` string in AW's adapter |
| OpenClaw | `registerAgentToolResultMiddleware` before the next model request |
| QwenPaw | Final AgentScope `ToolResponse` returned by acting middleware |
| Hermes | `transform_tool_result` final string callback |
| Pi SDK | Core `afterToolCall` content override after the original callback |
| Claude SDK | `PostToolUse` → `hookSpecificOutput.updatedToolOutput` native Bash envelope |
| AgentScope SDK 2.0.6 | Public factory Bridge returns the final `ToolResponse` |

OpenClaw requires its middleware API and explicit plugin enablement; AW's generated
native profile declares the middleware contract. An observational `after_tool_call`
return value cannot replace model-visible content.

Only a supported single text slot is projected. Media, multiple content blocks,
intermediate streaming chunks and unsuccessful tool results remain unchanged.
Replacement preserves native metadata and envelope fields. AW's Qoder adapter
currently serializes structured envelopes into a string replacement. The standalone
Tokenless Qoder plugin preserves an object only when rewrapping native Bash `stdout`;
other result shapes retain their JSON string replacement. The Bash object keeps all
other fields unchanged, and Qoder controls their rendering in model context.
AW infers `content_origin` using heuristic rules. An extracted command gives
`command_output`; without a command, tool names classify known shell tools as
`command_output`, known file-read tools as `file_content`, and other tools as
`api_response`.

Tokenless refines plain file prints such as `cat page.html` to `file_read` and uses
that origin in statistics. `file_read` retains eligible output compression and
protects HTML source; `file_content` bypasses compression.

For OpenClaw, after-event `tool_name` statistics and AW journal metadata use
lowercase policy names (for example, `Bash` becomes `exec`); before events retain
the raw name for sec-core lookup. Join phases by session/tool-call IDs, not names.

Recovery is explicitly `none`, so Tokenless may only apply candidates permitted
without an authorized recovery path. There is no additional compressed copy or
context message. `dry_run`, `no_savings` and unavailable recovery keep the original
result. CLI failures, invalid responses, identity mismatches, timeout and output
limits are AW failures handled by `on_error: report`; the native result is retained.
AW's persistent journal remains metadata-only and does not store replacement text.

Keep existing completion observers and custom Hooks before compression in the
`tool.after.steps` list. Qoder, QwenPaw, Hermes, Pi and AgentScope SDK run these steps
in their declared order when result
replacement is enabled; all observers see the original result. Only the final structured
step may request `replace_result`. A replacement followed by another enabled step
or a second replacement is rejected during admission. Earlier observers retain
their original Provider input shape; only the replacement Provider receives the
text projection. All steps share one event deadline, and a reported observer or
custom Hook failure does not suppress later steps while budget remains.

Qoder keeps independent native callbacks and orders only AW's after invocations
inside the service; it does not force the native `sequential` flag or change
external Hook scheduling. An explicitly configured native `sequential` setting
still follows Qoder's global matching-plan semantics. QwenPaw and AgentScope SDK register the chain
in reverse so native middleware unwinding preserves its order. Hermes retains
completion observers before its final result transform.

OpenClaw's native completion event occurs after its result middleware. Compression
therefore runs first; completion observers then run serially in their declared
order at the original native after seam, with native `error`, `durationMs` and other
completion fields. They receive OpenClaw's sanitized view of the pre-compression
result. The two phases share one AW deadline and once-only step claims. Pending
original snapshots are bounded to 32 tool calls across all sessions in the plugin
instance, and cleared at completion/session teardown. The serialized callback
frame, including both native views, must fit within 1 MiB, so the usable tool-text
size is smaller and depends on JSON escaping and metadata. Compression is skipped
when either snapshot or frame limit is reached. A missing middleware API disables
compression with a warning while leaving before enforcement and native completion
observation registered. The launch receipt reports
`degraded: "result_middleware_unavailable"`, and AW prints
`native hooks ready (degraded: result replacement unavailable)` without failing
startup. The receipt still counts configured steps; it does not claim that the
missing replacement handler was registered.
Existing Agent hooks outside the AW step list retain their
framework's scheduling. Disable overlapping native Tokenless plugins for these
sessions to avoid duplicate compression/statistics.

Provider messages retain AW's 1 MiB limit, including the original event and its
projected text. If the projection alone would cross the limit, AW omits it and
keeps the original event auditable; compression then returns no replacement. The CLI invocation shares the remaining AW budget and bounded
stdout/stderr. The Host bounds the whole Provider process; direct callers must
close stdin and bound its lifetime themselves.

To disable PostTool, remove the compression step; remove its Provider only if no
PreTool step still references it. Then stop
and restart AW using the updated configuration. Existing sessions are not reloaded.
Keep or remove the external Tokenless state directory according to your data needs.

Claude SDK uses the explicit worker factory described in the [AW guide](../agents/claude-sdk.md). Its single AW callback already awaits steps in order. Native Bash stdout and native HTTP MCP model-visible strings (structuredContent serialization or a single text block) are replaceable; managed SDK MCP keeps its own single-text replacement. The native callback does not expose reliable MCP business-error status. Existing native output-rewrite callbacks are rejected when AW replacement is configured.

## Read-only Panel queries

For desktop integrations, use one snapshot instead of parsing private configuration
or calling generic service RPC:

```bash
aw inspect --config /absolute/path/to/aw.yaml --json
```

Use matching AW binaries. The distribution's Tokenless configuration template registers
the optional view automatically. For existing configurations, stop Agents and the
original service before editing offline. Add this alongside the Tokenless
Provider's existing `transport`, not inside its private `config`:

```yaml
view:
  protocol: aw-provider-view/v1alpha1
  implementation: tokenless
  transport:
    type: stdio
    location: agent
    argv:
      - /absolute/path/to/aw-provider-tokenless
      - --view
      - --cli
      - /absolute/path/to/tokenless
      - --data-dir
      - /absolute/path/to/tokenless-state
```

Keep the CLI, data directory and user context identical to compression. Current
queries support the registered `stats.db`; a nonempty `TOKENLESS_STATS_DB` override
(or its effective DSH alias) returns unsupported. No component database is read
directly by AW. A missing store returns no_data without initialization. Querying an
existing store uses the public CLI, which may migrate or maintain that database;
this does not promise zero filesystem writes.

The snapshot uses `aw-panel/v1alpha1` and Unix millisecond fields
`generated_at_ms` / `observed_at_ms`. It contains service status, Provider cards
and at most 20 recent completed step metadata entries from the current service
generation, newest first. Restart clears that bounded presentation cache; durable
audit remains unchanged. Offline inspect never starts a service or prepares event
Providers. `health.summary` confirms configuration only; admission, native
readiness and backend liveness remain unknown, and adoption remains unverified.
Providers without a view remain usable and display unsupported metrics.

Tokenless metrics come from `stats summary --json --limit 200`, schema `1.1`.
The window covers the component store's latest 200 records before dry-run
filtering, potentially including other integrations. Show estimated selected
candidate savings with this scope, not daily, per-Agent, billed or net savings.
Recording state stays unknown; disabling recording can leave historical data.
No raw tool text, credentials, private argv, environment or configuration reaches
the snapshot. Existing component retention settings still apply.

View failures affect only that card. Queries have a two-second per-Provider and
three-second snapshot budget, plus bounded executor cleanup grace. Output is
limited to 1 MiB. Clients must coalesce refreshes, discard responses from older
requests/configurations/generations, and pause polling while hidden. Refresh at
most every five seconds. This CLI implements no GUI, approval or policy mutation.
To roll back to older AW binaries, remove optional `view` fields offline first.

The [schema](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/schemas/view-v1alpha1.schema.json)
uses `$defs/panel` for snapshots. [Fixtures](https://github.com/agentic-os-org/ANOLISA/tree/main/src/aw/crates/aw-provider/examples/views)
cover normal, offline, missing component, no data, partial failure and stale states.
The [developer contract](views.md) defines
registration, errors and correlation.

## Build from source

From the repository root on Linux:

```bash
cargo build --locked --manifest-path providers/tokenless/Cargo.toml
bash src/tokenless/packaging/build/setup-rtk.sh
cargo build --locked --manifest-path src/tokenless/Cargo.toml -p tokenless-cli
```

The setup script fetches and patches the pinned RTK source that the CLI links.

Use the resulting `providers/tokenless/target/debug/aw-provider-tokenless` and
`src/tokenless/target/debug/tokenless` paths in the shared example. To build an independent
bridge archive, select `COMPONENTS=tokenless` with the distribution `aw-packages` target.
The Tokenless backend remains an independently delivered core component.

Resident Claude clients can use `aw_claude.create_sdk_mcp_server` for in-process MCP results. The public handler seam supplies reliable `is_error`; successful single text blocks can be compressed, while error, multi-block, media and structured results retain their envelope. See the [managed MCP contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/adapters/claude-mcp.md). Schema/BeforeModel and Retrieve remain separate admitted-capability work.
