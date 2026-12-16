# Tokenless Provider integration reference

[中文版](../../../zh/aw/providers/tokenless.md)

Use this reference to integrate, configure, build, and inspect `aw-provider-tokenless` across Qoder CLI/SDK, OpenClaw, QwenPaw, Hermes, Pi, AgentScope SDK `2.0.6`, and Claude SDK.
For quick installation and daily operation, see [Use Tokenless](../../../../user-guide/en/aw/tokenless.md).

## Install and enable

- Install the Tokenless backend CLI separately from its owner (it embeds patched RTK `0.49.0`, so no separate `rtk` binary is required).
- Install AW core via Makefile and optional `aw-provider-tokenless` into a separate extension prefix (or reference an RPM/Makefile binary via absolute `transport.argv`). See [User commands](../../../../user-guide/en/aw/tokenless.md).
- For multi-target setups, start from [examples/aw.yaml](https://github.com/agentic-os-org/ANOLISA/blob/main/providers/tokenless/examples/aw.yaml) (AgentScope SDK: [aw.agentscope-lifecycle.yaml](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-service/examples/aw.agentscope-lifecycle.yaml) + [AgentScope guide](../agents/agentscope.md); Pi: [Pi guide](../agents/pi.md)).

Bridge contract:
- **Argv**: `aw-provider-tokenless --cli ABS_FILE --data-dir ABS_DIR` (legacy `--rtk`/`--rtk-sha256` flags are accepted and ignored by event mode, rejected by `--view`).
- **Private config**: `version: 1`. Short policy uses `tool_output_compression: best_effort`.
- **Protocol negotiation**: Calls `tokenless compress` (Protocol v2) with `TOKENLESS_DATA_DIR`. If an older CLI returns exit `2` on lossless-PostTool PreTool metadata, the bridge retries with baseline capabilities within the same deadline (caching fallback in writable `--data-dir` for ELF binaries; re-negotiating per call for wrapper scripts).
- **Privacy**: AW journal stores metadata only; Tokenless manages its own stats directory. See [Data and privacy](../../../../user-guide/en/aw/tokenless.md#data-and-privacy).

## PreTool and permission behavior

- Supported shell tools: `Bash`, `exec`, `terminal`, `shell`, `run_shell_command`, `execute_shell_command` (case-insensitive) with nonempty string `command`.
- **Same-call rewrite (`replace_input`, AW `0.1.1+`)**: Place `pre_tool` first in `tool.before.steps` with `effects: [replace_input]` only, set `on_error: block` on every before step, and run `sec-core` after rewrite. Supported on Qoder CLI/SDK, Claude SDK, QwenPaw, Hermes, Pi, and AgentScope. Native permission checks keep precedence.
- **OpenClaw (`2026.9.6`)**: Rejects `replace_input` because earlier approval plugins can freeze arguments; templates use `effects: [block]` retry suggestions for OpenClaw (existing `[block]` configs keep retry behavior).
- **RTK ownership detection**: Recognizes standalone `<configured-tokenless> rtk` (including quoted/escaped args and prefixes `env`, bare `sudo`, `noglob`, `command`, `exec`, `shadowenv exec --`) and passes `output_optimization: rtk` to PostTool.
- **Recovery**: Currently `none` (lossless `build_log_reduction` on pnpm works without Stash; `retrievable` progress omissions require recovery and are excluded). See [pnpm boundaries](../../../../user-guide/en/tokenless/index.md#pnpm-install-output).

### Keep PostTool compression without PreTool rewrite

Remove these step IDs from `events.tool.before.steps` (or `spec.events.tool.before.steps`):

| Template | Remove step IDs |
| --- | --- |
| `tokenless.json` | `rewrite-command`, `retry-command-openclaw` |
| `tokenless-openclaw.json` | `rewrite-command` |
| `sec-core-tokenless.json` | `rewrite-command`, `retry-command-openclaw` |
| `sec-core-tokenless-openclaw.json` | `rewrite-command` |

In combined templates, keep `tool.before` with `scan-code` and `on_error: block`. In Tokenless-only templates, remove the now-empty `tool.before` event. Keep `compress-result` (and `observe-completion` in combined templates).

## Result and failure behavior

| Framework | Model-visible replacement entry |
| --- | --- |
| Qoder | `PostToolUse` -> `hookSpecificOutput.updatedToolOutput` |
| OpenClaw | `registerAgentToolResultMiddleware` (runs before completion observers; max 32 pending snapshots and `1 MiB` callback frame; missing middleware degrades with warning `result_middleware_unavailable`) |
| QwenPaw | Final AgentScope `ToolResponse` returned by acting middleware |
| Hermes | `transform_tool_result` final string callback |
| Pi SDK | Core `afterToolCall` content override |
| Claude SDK | `PostToolUse` -> `hookSpecificOutput.updatedToolOutput` (Bash stdout, HTTP MCP text/`structuredContent`, and `aw_claude.create_sdk_mcp_server` single text block; see [Claude MCP contract](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/docs/design/en/adapters/claude-mcp.md)) |
| AgentScope SDK `2.0.6` | Public factory Bridge final `ToolResponse` |

Key rules:
- Projects one supported text slot only; media, multi-block, streaming chunks, and failed results stay unchanged.
- `content_origin` classifies command-backed calls and shell tools as `command_output` (Tokenless refines plain `cat` prints to `file_read`), file-read tools as `file_content` (bypasses compression), and others as `api_response`.
- Place observers and custom Hooks **before** `compress-result` in `tool.after.steps` (compression must be the final step). `dry_run`, `no_savings`, `> 1 MiB` projections, and CLI/timeout faults keep the original result under `on_error: report`.
- Disable overlapping native Tokenless plugins to avoid duplicate compression and stats. On OpenClaw, correlate before/after phases by session and tool-call ID (after lowercases names like `Bash` -> `exec`).
- To disable PostTool, remove `compress-result` (and the Provider if unused by PreTool) and restart AW.

## Read-only Panel queries

Query a single `aw-panel/v1alpha1` desktop snapshot without starting services:

```bash
aw inspect --config /absolute/path/to/aw.yaml --json
```

For manually maintained configs, stop Agents and the service, then add `view` alongside `transport` (not inside `config`):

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

- Reads `stats summary --json --limit 200` (schema `1.1`) from registered `stats.db` (`TOKENLESS_STATS_DB` overrides return `unsupported`; absent store returns `no_data` without creating files).
- Budgets: `2 s` per Provider, `3 s` total snapshot, `1 MiB` output; refresh at most every `5 s` and pause while hidden. Remove `view` offline before rolling back to older AW binaries.
- See [view-v1alpha1.schema.json](https://github.com/agentic-os-org/ANOLISA/blob/main/src/aw/crates/aw-provider/schemas/view-v1alpha1.schema.json), [View fixtures](https://github.com/agentic-os-org/ANOLISA/tree/main/src/aw/crates/aw-provider/examples/views), and [Read-only presentation contract](views.md).

## Build from source

From the repository root on Linux:

```bash
cargo build --locked --manifest-path providers/tokenless/Cargo.toml
bash src/tokenless/packaging/build/setup-rtk.sh
cargo build --locked --manifest-path src/tokenless/Cargo.toml -p tokenless-cli
```

Point your config to `providers/tokenless/target/debug/aw-provider-tokenless` and `src/tokenless/target/debug/tokenless`. To build a standalone bridge archive, run `aw-packages` with `COMPONENTS=tokenless`.
