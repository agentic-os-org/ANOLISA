# sec-core Provider

[中文版](README_zh.md)

The `sec-core` Provider brings AgentSecCore checks and tool failure diagnostics to AW on Linux.
Choose operations for code scanning, PII redaction, Skill verification, session binding, per-call Bash sandboxing or optional failure hints.
This directory maintains the AW bridge binary (`aw-provider-sec-core`). `src/agent-sec-core` supplies the backend CLI and daemon.

## Supported operations

| Operation | Hook phase | Purpose | Guide |
| --- | --- | --- | --- |
| `check_session_dir` | `tool.before` | Check explicit paths against the session root without a backend | [Session directory checks](../../docs/developer-guide/en/aw/providers/sec-core.md#check-session-directories-before-tool-calls) |
| `inject_violation_reason` | `tool.after` | On AW status `error`, check recent file denials in the Agent's process tree and append a possible cause to supported text results | [Access and limits](../../docs/developer-guide/en/aw/providers/sec-core.md#tool-failure-diagnostics) |
| `scan_code` | `tool.before` | Scan code or shell arguments before execution | [Configuration](../../docs/developer-guide/en/aw/providers/sec-core.md#configure-a-provider) |
| `scan_prompt`, `scan_user_input` | `input.submit` | Block prompt injection and sensitive user text before model calls | [Submission checks](../../docs/developer-guide/en/aw/providers/sec-core.md#user-submission-checks) |
| `scan_tool_input`, `scan_tool_output`, `check_final_tool_output` | `tool.before`, `tool.after` | Block sensitive tool arguments and mask or replace PII in tool results | [Tool PII example](examples/aw.tool-pii.yaml) |
| `check_skill` | `tool.before`, `input.submit` | Verify native `Skill` (`skill_view` on Hermes, slash Skill input on Pi) before loading | [Skill checks](../../docs/developer-guide/en/aw/providers/sec-core.md#validate-skills-before-loading) · [Pi setup](../../docs/developer-guide/en/aw/agents/pi.md#validate-skill-submissions) |
| `sandbox_bash_approval` | `tool.before` | Requires `bash_sandbox_approval: true`; asks the native host once when the PDP requires approval, showing the command, directory and requested permissions | [Bash sandbox guide](../../docs/user-guide/en/agent-sec-core/sandbox.md#sandbox-aw-bash-calls) |
| `sandbox_bash` | `tool.before` | Prepares per-call Bash sandbox permissions via `replace_input`; single-step by default, or consumes the prior confirm approval when `bash_sandbox_approval: true` | [Bash sandbox guide](../../docs/user-guide/en/agent-sec-core/sandbox.md#sandbox-aw-bash-calls) |
| `bind_session` | `session.start` | Assign durable Linux session slots for tool-thread attribution | [Session registry](../../docs/developer-guide/en/aw/providers/sec-core.md#bind-linux-tool-sessions) |

## Choose transport and failure behavior

| Option | Values | Behavior |
| --- | --- | --- |
| `--transport` | `cli` (default) \| `daemon` | `daemon` executes scan operations over `--socket` without spawning `agent-sec-cli`. Pass `--cli` if you also use `check_skill` or `sandbox_bash`. Switch back to `--transport cli` to roll back. |
| `pii.output_mode` | `mask` \| `replace_result` \| `observe` | `mask` preserves surrounding text (requires a V2 backend returning `summary.ruleset_id`). `replace_result` replaces the text slot with a safety message. `observe` reports findings only. |
| `unmapped_tool` | error (default) \| `observe` | `scan_code` fails by default if a selected tool is missing from `config.tools`. Set `unmapped_tool: observe` to observe without scanning. |
| `on_error` | `report` \| `block` \| `withhold_result` | The optional diagnostic example uses `report`. Use `mode: block` and `on_error: block` for required pre-execution checks. Use `on_error: withhold_result` for required output checks. |
| `bash_sandbox_approval` | `false` (default) \| `true` | `false` runs one-step `sandbox_bash` for entrypoints supporting only `replace_input`; `true` enables `sandbox_bash_approval` plus `sandbox_bash` wrap for interactive entrypoints supporting both `ask` and `replace_input`. Requires `bash_sandbox`. |

For `scan_code`, select tools with `match.tools` using standard names (`bash`) or exact selectors (`native:<adapter>:<name>`), and map normalized `event.tool.name` values in `config.tools`.
In the bundled [Qoder example](examples/aw.yaml), native `Bash` runs in both phases and unlisted tools remain native.
For Skill checks, set `config.skill: true` and bind `check_skill` on `tool.before` (or `input.submit` on Pi).

## Build, install, and test

Run these commands from the repository root on Linux:

1. Build the bridge binary.

   ```bash
   make -C providers/agent-sec-core build
   ```

2. Stage an installation into a target root. Omit `DESTDIR` to install directly with your current permissions, or set `AWPRJ` to namespace private paths.

   ```bash
   make -C providers/agent-sec-core install PREFIX=/usr/local DESTDIR="$PWD/target/aw-root"
   ```

   Installation copies only the bridge binary (`aw-provider-sec-core`), examples, private schemas, and docs. Install and start the `agent-sec-core` backend separately.

3. Run the unit and daemon-transport tests.

   ```bash
   cargo test --locked --manifest-path providers/agent-sec-core/Cargo.toml
   cargo test --locked --manifest-path providers/agent-sec-core/Cargo.toml --features testing --test daemon_transport
   ```

   Confirm that both `cargo test` commands report `0 failed`.

Set the first entry in `spec.providers.<id>.transport.argv` to the installed absolute path of `aw-provider-sec-core`. The diagnostic example uses `security` as the Provider ID.
To build independent distribution archives, follow the [build guide](../../contribute/en/aw/building.md).

## Ownership and references

- Maintainer: `@kongche-jbw` ([CODEOWNERS](../../.github/CODEOWNERS))
- License: [Apache-2.0](../../LICENSE)
- Backend source: [agent-sec-core](../../src/agent-sec-core/README.md)
- Full configuration and operations: [sec-core Provider guide](../../docs/developer-guide/en/aw/providers/sec-core.md)
- Examples: [aw.yaml](examples/aw.yaml) · [aw.tool-pii.yaml](examples/aw.tool-pii.yaml) · [aw.violations.yaml](examples/aw.violations.yaml) · [Contribution and distribution](../README.md)
