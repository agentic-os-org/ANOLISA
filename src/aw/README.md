# AW

[中文版](README_zh.md)

AW provides unified Hook orchestration, managed MCP checks, and hot policy updates for AI Agents and SDK applications on Linux.
One policy file composes pre-tool security checks (`sec-core`), post-tool output compression (`Tokenless`), and custom Providers across CLI Agents, native framework adapters, and custom Python or Node.js applications.
Supported resident hosts update active policy after active tasks drain, without restarting the host process.
Each Agent keeps its own models, UI, and native permissions.

<a id="install-and-use"></a>
<a id="installation-and-first-run"></a>

## 5-minute quickstart

### Prerequisites

- Linux host with AW core installed under `$AW_PREFIX` and `aw` on `PATH` (see the [installation guide](../../docs/user-guide/en/aw/installation.md)).
- Target Agent installed and signed in. The steps below use `qodercli` on `PATH`.

### Initialize, validate, and run

1. Create a private working directory and workspace with mode `700`.

   ```bash
   export AW_HOME="$HOME/aw"
   install -d -m 700 "$AW_HOME" "$AW_HOME/workspace"
   ```

2. Generate a starter configuration for Qoder CLI.

   ```bash
   aw config init --prefix "$AW_PREFIX" \
     --config "$AW_HOME/aw.yaml" --state-dir "$AW_HOME/state" \
     --qoder "$(command -v qodercli)"
   ```

3. Validate the configuration file.

   ```bash
   aw config validate --config "$AW_HOME/aw.yaml"
   ```

   Confirm that `aw` prints `configuration valid` and exits with `0`.

4. Launch Qoder from the workspace through AW.

   ```bash
   cd "$AW_HOME/workspace"
   aw run --config "$AW_HOME/aw.yaml" --agent qoder
   ```

5. Ask Qoder to read the current directory with a tool, and approve its native permission prompt.

6. When you finish, inspect and stop the local AW service.

   ```bash
   aw service status --config "$AW_HOME/aw.yaml"
   aw service stop --config "$AW_HOME/aw.yaml"
   ```

   Confirm that `aw service status` reports the socket state before stopping and that `aw service stop` exits with `0`.

### Choose a policy and integration path

| Need | Recommended path | Guide |
| --- | --- | --- |
| Enable or toggle Providers quickly | Use an `aw/v1alpha2` short capability policy (enables Shell scanning and tool-output compression via `providers.<id>.<capability>: enforce \| best_effort`) | [Configuration and launch](../../docs/user-guide/en/aw/configuration.md) |
| Customize Hook steps, matchers, or Provider transports | Write an explicit `aw/v1alpha1` configuration | [Configuration reference](../../docs/developer-guide/en/aw/configuration.md) |
| Launch a supported CLI Agent directly | Run `aw run --config aw.yaml --agent <target>` | [Configuration and launch](../../docs/user-guide/en/aw/configuration.md) |
| Attach to a running resident SDK application | Run `aw connect --config aw.yaml --sdk-pid <PID>` | [Runtime SDK guide](../../docs/developer-guide/en/aw/deployment/native-sdk.md) |

## Shared capabilities

| Capability | What you can do |
| --- | --- |
| Hook orchestration | Match rules by target and tool, compose `sec-core`, `Tokenless`, and custom Providers, and enforce step order, deadlines, and audit logs. |
| Application functions | Pin fingerprinted Python or Node.js tool functions with [`sdk.profile_files`](../../docs/user-guide/en/aw/configuration.md#pin-application-tool-functions). |
| Managed MCP | Enforce the same Hook policies at supported tool-call boundaries, checking caller identity and approved arguments. |
| Policy updates | Apply a new policy (`aw update`) to a supported idle instance so later tasks use the new revision. |

Adapters connect native Agent events and apply supported effects; Providers evaluate policies.
AW core runs without Providers. Install `sec-core` when you need security scanning, or install `Tokenless` when you need tool output compression.
Tool result replacement applies only to authorized slots, and native Agent permission checks keep precedence.

## Hook support matrix

✓ Declared with contract coverage; × unsupported. Generated from the [regression manifest](tests/regression-matrix.json). See [capability support](../../docs/user-guide/en/aw/capabilities.md) for native replacement limits, Skill checks, MCP, policy updates, and [verified baselines](../../docs/developer-guide/en/aw/native-agents.md).

The AgentScope 2.0.6 factory and QwenPaw 2.2.2.post1 resident App can check each main reply Chat Completions request. The application-owned [Codex Responses gateway](../../docs/developer-guide/en/aw/agents/codex.md#check-responses-before-dispatch) requires a separate SDK check.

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

### 16-Hook coverage by Agent

Legend: `o` observe, `b` block, `ri` replace_input, `rr` replace_result, `a` ask, `×` unsupported.

Generated from [tests/regression-matrix.json](tests/regression-matrix.json). This table shows declared default profiles; conditional approval profiles appear above.
AW Service and AgentSight emit `runtime.observed`, `runtime.exited`, and `coverage.changed`, so Agent adapters omit them.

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

<a id="hook-support"></a>
<a id="adapter-capability-coverage"></a>

## Dual-language Runtime SDKs

AW packages 8 independent SDKs (2 core packages and 6 optional framework adapter packages) so applications keep native startup, authentication, and scheduling:

| Language | Core package | Optional framework adapters |
| --- | --- | --- |
| Python (`>=3.11`) | `anolisa-aw-sdk` (`aw_sdk`, `aw_sdk.sources`) | `anolisa-aw-sdk-claude`, `anolisa-aw-sdk-qwenpaw` |
| TypeScript / Node.js (`>=22`) | `@anolisa/aw-sdk` (`@anolisa/aw-sdk`, `@anolisa/aw-sdk/sources`) | `@anolisa/aw-sdk-qoder`, `@anolisa/aw-sdk-pi`, `@anolisa/aw-sdk-deepseek-harness`, `@anolisa/aw-sdk-openclaw` |

- **Custom Python or Node.js Agents**: Install the core package and wrap input or tool methods with `LanguageSource` (`aw_sdk.sources` or `@anolisa/aw-sdk/sources`).
- **Resident framework applications**: Install the matching adapter package, generate startup hints with `aw config descriptor`, launch natively, and attach with `aw connect --config aw.yaml --sdk-pid PID`.

See the [Runtime SDK guide](../../docs/developer-guide/en/aw/deployment/native-sdk.md) and [Python SDK guide](../../docs/developer-guide/en/aw/deployment/python-sdk.md) for runnable examples and deployment descriptors.

## Provider protocol

External security, compression, policy, or snapshot tools connect to AW through the `aw-provider/v1alpha2` stdio JSON protocol without linking Rust libraries:

1. Implement three one-shot JSON methods over stdin/stdout: `describe`, `validate_config`, and `invoke`.
2. Reference the installed executable in `aw.yaml` under `providers.<id>.transport.argv`, or package it as an optional local extension bundle.
3. Review the first-party reference implementations in `providers/agent-sec-core` and `providers/tokenless`.

See [Provider development](../../docs/developer-guide/en/aw/providers/index.md) for a minimal standalone skeleton, and [Provider protocol](../../docs/developer-guide/en/aw/providers/protocol.md) for schemas and admission rules.

## Documentation

| Task | Guide |
| --- | --- |
| Install and complete a first run | [Quickstart](../../docs/user-guide/en/aw/index.md) · [Installation](../../docs/user-guide/en/aw/installation.md) |
| Look up every subcommand and option | [CLI reference](../../docs/user-guide/en/aw/cli-reference.md) |
| Select an Agent, configure rules, and update policy | [Configuration and launch](../../docs/user-guide/en/aw/configuration.md) |
| Compare Hook, Skill, MCP, and policy-update support | [Capability matrix](../../docs/user-guide/en/aw/capabilities.md) |
| Enable output compression or security checks | [Tokenless](../../docs/user-guide/en/aw/tokenless.md) · [sec-core](../../docs/user-guide/en/aw/security.md) |
| Inspect runtime and audit records | [AgentSight](../../docs/user-guide/en/aw/observability.md) · [Operations](../../docs/user-guide/en/aw/operations.md) |
| Integrate SDKs, independent instances, or custom Providers | [Developer guide](../../docs/developer-guide/en/aw/index.md) |

<a id="code-architecture"></a>
<a id="development-and-validation"></a>

See the [architecture overview](docs/design/en/architecture.md) for framework and Provider ownership and call paths.
See [Contributing](CONTRIBUTING.md) for local verification commands, starter contribution areas, and CI gates.
